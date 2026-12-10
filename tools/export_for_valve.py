# -*- coding: utf-8 -*-
"""Выгрузить установленные русские наборы в for_valve (готовые файлы для Valve).

Файлы берутся из архивов игры - там уже лежит результат установки: переводы
Valve плюс наши, в формате игры (UTF-8 с BOM, CRLF).

    python tools/export_for_valve.py
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), 'app'))

from install_ru import Vpk, parse_localization_dir, SETS  # noqa

GAME = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))), 'game', 'dota')
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   'for_valve')


def main():
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    vpk = Vpk(GAME)
    loc = parse_localization_dir(vpk)
    os.makedirs(OUT, exist_ok=True)
    for set_name in SETS:
        entry = loc.get(set_name, {}).get('russian')
        if not entry:
            print('%-24s нет в архиве' % set_name)
            continue
        blob = vpk.read(entry['folder'], entry['off'], entry['size'])
        path = os.path.join(OUT, '%s_russian.txt' % set_name)
        with open(path, 'wb') as f:
            f.write(blob)
        print('%-24s %8d байт' % (set_name, len(blob)))


if __name__ == '__main__':
    main()
