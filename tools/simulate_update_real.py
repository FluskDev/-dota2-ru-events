# -*- coding: utf-8 -*-
"""Имитация обновления Steam на настоящей игре и проверка автовосстановления.

Шаг 1: дерево pak01_dir.vpk возвращается к виду Valve (как это делает Steam
при обновлении) - перевод в архивах остаётся, но клиент его уже не видит.
Шаг 2: запускается фоновая задача, как это делает Windows.
Шаг 3: проверяется, что перевод вернулся и контрольные суммы сошлись.
"""

import hashlib
import json
import os
import struct
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'app'))

import install_ru as inst

REAL_STATE = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Dota2RuMidway')


def simulate_steam_update(dota_dir):
    """Steam заменил pak01_dir.vpk новым деревом - перевод стал невидимым."""
    path = os.path.join(dota_dir, 'pak01_dir.vpk')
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
    data[arc_end:arc_end + 16] = hashlib.md5(bytes(tree)).digest()
    data[arc_end + 16:arc_end + 32] = hashlib.md5(bytes(section)).digest()
    data[arc_end + 32:arc_end + 48] = hashlib.md5(bytes(data[:arc_end + 32])).digest()
    with open(path, 'wb') as f:
        f.write(data)
    print('имитация обновления: дерево вернулось к виду Valve')


def translation_alive(dota_dir):
    """Виден ли наш перевод в дереве архива."""
    vpk = inst.Vpk(dota_dir)
    loc = inst.parse_localization_dir(vpk)
    with open(os.path.join(REAL_STATE, 'backup', 'manifest.json'), encoding='utf-8') as f:
        manifest = json.load(f)
    alive = 0
    for set_name, info in manifest['sets'].items():
        now = loc.get(set_name, {}).get('russian')
        donor = info['donor_entry']
        if now and (now['folder'], now['off']) == (donor[2], donor[3]):
            alive += 1
    return alive


def main():
    dota_dir = inst.find_game()
    print('игра: %s' % dota_dir)
    print()
    print('до обновления: наборов с нашим переводом - %d из %d'
          % (translation_alive(dota_dir), len(inst.SETS)))
    simulate_steam_update(dota_dir)
    print('после обновления: наборов с нашим переводом - %d из %d'
          % (translation_alive(dota_dir), len(inst.SETS)))

    print()
    print('запускаю фоновую задачу, как это делает Windows...')
    out = subprocess.run(['schtasks', '/Run', '/TN', inst.TASK_NAME],
                         capture_output=True, text=True)
    print(out.stdout.strip() or out.stderr.strip())

    for _ in range(60):
        import time
        time.sleep(2)
        if translation_alive(dota_dir) == len(inst.SETS):
            break
    alive = translation_alive(dota_dir)
    print('после задачи: наборов с нашим переводом - %d из %d' % (alive, len(inst.SETS)))
    vpk = inst.Vpk(dota_dir)
    print('контрольные суммы архива: %s' % ('OK' if vpk.check_checksums() else 'НЕ СОШЛИСЬ'))
    ok = alive == len(inst.SETS) and vpk.check_checksums()
    print()
    print('ИТОГ: %s' % ('перевод вернулся сам' if ok else 'НЕ ВЕРНУЛСЯ'))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
