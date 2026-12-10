"""Собрать dota2-ru-midway.zip из исходников этого репозитория.

Скачивает встроенный Python и колесо blake3, складывает всё в один архив,
который игроки распаковывают и запускают install.bat.
"""

import json
import os
import shutil
import sys
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(ROOT, '_build')
PKG = os.path.join(BUILD, 'dota2-ru-midway')
OUT = os.path.join(ROOT, 'dota2-ru-midway.zip')

PY_URL = 'https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip'
APP_FILES = ('install_ru.py', 'translations.json', 'english.json')
ROOT_FILES = ('install.bat', 'uninstall.bat', 'check.bat', 'README.txt')


def fetch(url, path):
    if os.path.exists(path) and os.path.getsize(path) > 0:
        print('уже скачано: %s' % os.path.basename(path))
        return
    print('скачиваю %s' % url)
    with urllib.request.urlopen(url, timeout=180) as response, open(path, 'wb') as out:
        shutil.copyfileobj(response, out)


def blake3_wheel_url():
    with urllib.request.urlopen('https://pypi.org/pypi/blake3/json', timeout=60) as response:
        data = json.load(response)
    for item in data['urls']:
        name = item['filename']
        if name.endswith('.whl') and 'cp311' in name and 'win_amd64' in name:
            return item['url']
    raise SystemExit('не нашёл колесо blake3 для cp311 / win_amd64')


def main():
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    # встроенный Python и колесо blake3 кэшируются в _build, чтобы сборка
    # не требовала интернет каждый раз
    if os.path.isdir(PKG):
        shutil.rmtree(PKG)
    os.makedirs(os.path.join(PKG, 'app'), exist_ok=True)

    for name in APP_FILES:
        shutil.copy2(os.path.join(ROOT, 'app', name), os.path.join(PKG, 'app', name))
    for name in ROOT_FILES:
        shutil.copy2(os.path.join(ROOT, name), os.path.join(PKG, name))

    py_dir = os.path.join(PKG, 'python')
    os.makedirs(py_dir)
    py_zip = os.path.join(BUILD, 'python-embed.zip')
    fetch(PY_URL, py_zip)
    with zipfile.ZipFile(py_zip) as archive:
        archive.extractall(py_dir)

    site = os.path.join(py_dir, 'Lib', 'site-packages')
    os.makedirs(site)
    wheel = os.path.join(BUILD, 'blake3.whl')
    fetch(blake3_wheel_url(), wheel)
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.namelist():
            if member.startswith('blake3/') and not member.endswith('/'):
                target = os.path.join(site, member.replace('/', os.sep))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with archive.open(member) as src, open(target, 'wb') as dst:
                    shutil.copyfileobj(src, dst)

    with open(os.path.join(py_dir, 'python311._pth'), 'w', encoding='ascii') as f:
        f.write('python311.zip\n.\nLib\\site-packages\n')

    if os.path.exists(OUT):
        os.remove(OUT)
    with zipfile.ZipFile(OUT, 'w', zipfile.ZIP_DEFLATED) as archive:
        for root, dirs, files in os.walk(PKG):
            dirs[:] = [d for d in dirs if d != '__pycache__']
            for name in files:
                if name.endswith('.pyc'):
                    continue
                full = os.path.join(root, name)
                archive.write(full, os.path.relpath(full, BUILD))
    print('готово: %s (%.1f МБ)' % (OUT, os.path.getsize(OUT) / 1024 / 1024))


if __name__ == '__main__':
    main()
