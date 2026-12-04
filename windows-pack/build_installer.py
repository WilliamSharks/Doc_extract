"""Wrap the audited Windows directory with NSIS. Both actions work offline."""
import argparse
import fcntl
import mmap
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib
from collections import defaultdict
from pathlib import Path

import verify as v
from build import WORK, sha_file


DIST = v.BASE / 'dist'
PAYLOAD = DIST / v.TITLE
PORTABLE_ZIP = DIST / (v.TITLE + '.zip')
INSTALLER = DIST / (v.TITLE + '-安装程序.exe')
SCRIPT = v.BASE / 'installer' / (v.TITLE + '.nsi')
UNINSTALLER = '卸载.exe'
# Modern UI assets are unpacked only to the NSIS process's temporary directory.
UI_FILES = {'$PLUGINSDIR/' + name for name in ('System.dll', 'nsDialogs.dll', 'modern-wizard.bmp')}


def installed_path(name):
    return '$INSTDIR' + ('\\' + name.replace('/', '\\') if name else '')


def installer_manifest():
    hashes, directories, packages = v.audit(PAYLOAD, PORTABLE_ZIP, require_frozen=True)
    hashes['README.md'] = sha_file(v.SOURCE / 'README.md')
    return hashes, directories, packages


def prepare_layout(layout, files, directories):
    """Stage the frozen payload with the repository README and generate literal NSIS instructions."""
    payload = layout / v.TITLE
    shutil.copytree(PAYLOAD, payload)
    shutil.copyfile(v.SOURCE / 'README.md', payload / 'README.md')
    children = defaultdict(list)
    for name in sorted(files):
        children[name.rpartition('/')[0]].append(name)
    install, remove = [], []
    for directory in ['', *sorted(directories)]:
        install.append(f'SetOutPath "{installed_path(directory)}"')
        for name in children[directory]:
            # The audited names contain no NSIS variable/preprocessor substitutions.
            v.need('$' not in name, f'载荷文件名含 NSIS 元字符 {name}')
            install.append(f'File "${{PAYLOAD}}/{name}"')
            remove.append(f'Delete "{installed_path(name)}"')
    remove.append('IfErrors failed')
    # Remove children before parents. RMDir leaves any nonempty directory alone.
    for directory in sorted(directories, reverse=True):
        remove.append(f'RMDir "{installed_path(directory)}"')
    for name, lines in [('install', install), ('uninstall', remove)]:
        (layout / (name + '.nsh')).write_text('\n'.join(lines) + '\n', encoding='utf-8-sig')


def compiler_args(layout, output, *options):
    return ['makensis', '-NOCD', '-NOCONFIG', '-WX', *options, f'-DPAYLOAD={layout / v.TITLE}',
            f'-DLAYOUT={layout}', f'-DOUTPUT={output}', str(SCRIPT)]


def seven_zip(*args):
    return subprocess.run(['7z', *args], check=True, stdout=subprocess.PIPE, encoding='utf-8',
                          env=dict(os.environ, LC_ALL='C.UTF-8')).stdout


def check_nsis_pe(path):
    with path.open('rb') as binary:
        stub = binary.read(256 * 1024)
        v.check_pe(stub, path.name)
        # NSIS's trailing CRC covers the full stream, including uninstall code,
        # after the stub's first 512 bytes and before the checksum itself.
        with mmap.mmap(binary.fileno(), 0, access=mmap.ACCESS_READ) as image:
            with memoryview(image)[512:-4] as covered:
                v.need(zlib.crc32(covered) == struct.unpack_from('<I', image, len(image) - 4)[0],
                       f'NSIS CRC 校验失败 {path.name}')
    pe_offset = struct.unpack_from('<I', stub, 60)[0]
    v.need(struct.unpack_from('<H', stub, pe_offset + 24 + 68)[0] == 2, '安装器必须使用 Windows GUI 子系统')
    v.need(re.findall(rb'<requestedExecutionLevel\s+level="([^"]+)"', stub) == [b'asInvoker'],
           f'PE 清单未声明使用当前用户权限 {path.name}')


def compile_installer(layout, output, verbosity='-V3'):
    subprocess.run(compiler_args(layout, output, verbosity), cwd=layout, check=True)
    uninstaller = layout / 'uninstaller.audit.exe'
    check_nsis_pe(uninstaller)
    return uninstaller


def check_archive(path, expected, extracted):
    """Check every archive name before extraction, then audit the extracted bytes."""
    hashes, directories, packages = expected
    check_nsis_pe(path)
    listing = seven_zip('l', '-slt', str(path))
    header, separator, members = listing.partition('\n----------\n')
    v.need(separator and {'Type = Nsis', 'Solid = +', '64-bit = +', 'Method = Deflate'} <= set(header.splitlines()),
           '安装程序不是 AMD64 固体 Deflate NSIS 安装包')
    names = [line[7:] for line in members.splitlines() if line.startswith('Path = ')]
    v.need(len(names) == len(set(names)), '安装包内出现重复路径')
    # Depending on 7z's NSIS decoder, WriteUninstaller can also be listed as a file.
    payload_names = set(names) - UI_FILES - {UNINSTALLER}
    for name in sorted(payload_names):
        v.check_path(name)
    v.need(payload_names == hashes.keys(), '安装包文件表与安装载荷清单不同')
    v.need(UI_FILES <= set(names), '缺少 NSIS 界面组件')
    seven_zip('x', '-y', '-bd', '-bb0', '-x!$PLUGINSDIR', '-x!' + UNINSTALLER,
              '-o' + str(extracted), str(path))
    source = v.read_product()
    actual_hashes, actual_dirs, actual_packages = v.inspect(v.directory_entries(extracted), source)
    v.need(actual_hashes == hashes and actual_dirs == directories and actual_packages == packages,
           '7z 解包后，文件摘要、目录或依赖与安装载荷清单不同')
    unpacked = sum((extracted / name).stat().st_size for name in hashes)
    size = path.stat().st_size
    v.need(size <= PORTABLE_ZIP.stat().st_size * 1.15 and size < unpacked * .75,
           '安装程序体积超出压缩发行物范围')
    print(f'安装包 AMD64 PE32+，NSIS 固体 Deflate，载荷 {len(hashes)} 个文件、{len(directories)} 个目录，'
          f'解包 {unpacked} 字节，逐文件 SHA-256 一致，违禁项 0。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify-only', action='store_true', help='只核验已有安装程序')
    args = parser.parse_args()
    WORK.mkdir(exist_ok=True)
    with (WORK / 'build.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        expected = installer_manifest()
        # Keep the candidate on the output filesystem so publication is atomic.
        with tempfile.TemporaryDirectory(prefix='installer-', dir=DIST) as tmp:
            stage = Path(tmp)
            candidate = INSTALLER if args.verify_only else stage / INSTALLER.name
            if not args.verify_only:
                prepare_layout(stage, expected[0], expected[1])
                compile_installer(stage, candidate)
            check_archive(candidate, expected, stage / 'extracted' / v.TITLE)
            if not args.verify_only:
                candidate.replace(INSTALLER)
        print(f'{INSTALLER}  {INSTALLER.stat().st_size} 字节  SHA-256 {sha_file(INSTALLER)}')


if __name__ == '__main__':
    try:
        main()
    except (OSError, v.Invalid, zipfile.BadZipFile, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
