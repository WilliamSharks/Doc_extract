"""Build on Linux. All build products and caches stay beside the product tree."""
import argparse
import base64
import csv
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import parse_wheel_filename

from verify import (BASE, EXE, LIBRARY_TOOLS, PTH, REQUIREMENTS_LOCK, SOURCE, TARGET_TAGS, TITLE, VERSION,
                    ZIP_NAME, Invalid, audit, check_pe, check_requirements_lock, check_stdlib, need,
                    read_product, safe_name, source_text_digest)

CACHE = BASE / 'cache'
WORK = BASE / 'build'
EMBED = f'python-{VERSION}-embed-amd64.zip'
STDLIB_SOURCE = f'Python-{VERSION}.tar.xz'
PYTHON_HASHES = {EMBED: '4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3',
                 STDLIB_SOURCE: '07ab697474595e06f06647417d3c7fa97ded07afc1a7e4454c5639919b46eaea'}
INDEX = 'https://pypi.org/simple'
PIP_TARGET = ['--platform', 'win_amd64', '--implementation', 'cp', '--abi', 'cp312',
              '--python-version', VERSION, '--only-binary=:all:', '--no-deps']
DROP_DIRS = {'tests', 'test', '__pycache__', '.pytest_cache', '.github', '.agents', '.ruff_cache', '.mypy_cache'}


def sha_file(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def run(args, *, cwd=BASE, extra=None):
    # Ignore host package indexes, Go toolchain downloads and virtual environments.
    keep = ('PATH', 'LANG', 'LC_ALL', 'TZ', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE',
            'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'no_proxy')
    env = {k:os.environ[k] for k in keep if k in os.environ}
    temporary = WORK/'tmp'
    temporary.mkdir(exist_ok=True)
    env.update(TMPDIR=str(temporary), PIP_CONFIG_FILE=os.devnull, PYTHONDONTWRITEBYTECODE='1', GOTOOLCHAIN='local',
               GOTELEMETRY='off', GOPROXY='off', GOSUMDB='off', GOWORK='off', GOCACHE=str(CACHE/'go'))
    env.update(extra or {})
    # Package managers may include the user's transport settings in error output.
    # Only emit package names or generic network errors to logs.
    result = subprocess.run(args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if result.returncode:
        text = result.stdout.lower()
        network = any(word in text for word in (b'dns', b'network', b'connection', b'socket', b'failed to fetch', b'send request'))
        reason = '未能访问官方下载源' if network else f'退出码 {result.returncode}'
        if Path(args[0]).name == 'go':
            print(result.stdout.decode(errors='replace'), file=sys.stderr)
        raise Invalid(f'{Path(args[0]).name} {reason}')


def build_launcher():
    path = WORK / EXE
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        binary = Path(tmp) / EXE
        run(['go','build','-trimpath','-buildvcs=false','-ldflags=-s -w -buildid=', '-o',str(binary),'.'],
            cwd=BASE/'launcher', extra=dict(CGO_ENABLED='0', GOOS='windows', GOARCH='amd64'))
        check_pe(binary.read_bytes(), EXE, console=True)
        binary.replace(path)
    print(f'启动器 {path}，{path.stat().st_size} 字节')
    return path


class PythonRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urllib.parse.urlparse(newurl)
        need(url.scheme == 'https' and url.hostname in ('www.python.org', 'python.org'), 'CPython 下载重定向到非官方来源')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def python_archive(name, offline):
    directory = CACHE/'python'
    directory.mkdir(exist_ok=True)
    path = directory/name
    pin = directory/(name+'.sha256')
    if path.is_file():
        expected = PYTHON_HASHES[name]
        need(sha_file(path) == expected, f'CPython 缓存校验失败 {name}')
        if pin.is_file():
            need(pin.read_text().strip() == expected, f'CPython 缓存摘要不符 {name}')
        else:
            pin.write_text(expected+'\n')
        return path
    need(not offline, f'离线缓存缺少官方 {name}')
    url = f'https://www.python.org/ftp/python/{VERSION}/{name}'
    opener = urllib.request.build_opener(PythonRedirect())
    try:
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            download = Path(tmp)/name
            with opener.open(url, timeout=45) as response, download.open('wb') as out:
                shutil.copyfileobj(response, out)
            value = sha_file(download)
            need(value == PYTHON_HASHES[name], f'CPython 归档与固定的 SHA-256 不符 {name}')
            if pin.exists():
                need(value == pin.read_text().split()[0], f'CPython 摘要与已固定版本不一致 {name}')
            else:
                stamp = Path(tmp)/'sha256'
                stamp.write_text(value+'\n')
                stamp.replace(pin)
            download.replace(path)
            return path
    except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
        raise Invalid(f'无法从 python.org 获取 {name}（{type(err).__name__}）') from None


def wheel_cache(offline):
    requirements = SOURCE/'requirements.txt'
    data = requirements.read_bytes()
    for line in data.decode('utf-8').splitlines():
        if line.strip() and not line.startswith('#'):
            need(not Requirement(line).url, '依赖必须来自 PyPI')
    key = source_text_digest(data)[:16]
    directory = CACHE/f'cp312-win_amd64-{key}'
    directory.mkdir(exist_ok=True)
    lock = directory/'requirements.lock'
    if REQUIREMENTS_LOCK.exists():
        check_requirements_lock(data, REQUIREMENTS_LOCK.read_text(encoding='utf-8'))
        lock = REQUIREMENTS_LOCK
    wheelhouse = directory/'wheels'
    pip = [sys.executable,'-m','pip','--isolated','--disable-pip-version-check','--no-cache-dir']
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        tmp = Path(tmp)
        if not lock.is_file():
            need(not offline, '缺少 Windows 平台的带哈希依赖锁')
            # pip --platform alone evaluates some Requires-Dist markers for the host OS.
            # Resolve extras and all transitive markers for Windows before invoking pip.
            run(['uv','--no-config','--cache-dir',str(CACHE/'uv'),'pip','compile',str(requirements),
                 '--default-index',INDEX,'--python-platform','x86_64-pc-windows-msvc','--python-version',VERSION,
                 '--no-python-downloads','--only-binary=:all:','--generate-hashes',
                 '--exclude-newer','2026-12-03T00:00:00Z',
                 '--no-header','--no-annotate','--no-progress','--output-file',str(tmp/'requirements.lock')],
                extra={'UV_HTTP_RETRIES':'1','UV_HTTP_TIMEOUT':'20','NETRC':os.devnull})
            (tmp/'requirements.lock').replace(lock)
        if not wheelhouse.is_dir():
            need(not offline, '缺少锁定的 Windows wheel 缓存')
            wheels = tmp/'wheels'
            wheels.mkdir()
            run([*pip,'download','--index-url',INDEX,'--retries','1','--timeout','20',*PIP_TARGET,
                 '--require-hashes','--dest',str(wheels),'-r',str(lock)])
            wheels.replace(wheelhouse)
    wheels = list(wheelhouse.iterdir())
    need(wheels, 'Windows wheel 缓存为空')
    for wheel in wheels:
        need(wheel.is_file() and not wheel.is_symlink() and wheel.suffix == '.whl', 'wheel 缓存含其他文件')
        name, _, _, tags = parse_wheel_filename(wheel.name)
        need(name != 'uvloop' and bool(tags & TARGET_TAGS), f'错误的目标 wheel {name}')
    return pip, lock, wheelhouse


def zip_entry(name, directory=False):
    info = zipfile.ZipInfo(name + ('/' if directory else ''), date_time=(1980,1,1,0,0,0))
    info.create_system = 3
    mode = 0o40755 if directory else 0o100644
    info.external_attr = (mode << 16) | (0x10 if directory else 0)
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def stdlib_from_source(original, source, dest):
    # The official embed ZIP ships precompiled stdlib bytecode. Keep its module
    # selection, substituting the matching official .py sources inside python312.zip.
    files, wanted = {}, set()
    with zipfile.ZipFile(original) as archive:
        for entry in archive.infolist():
            name = entry.filename.rstrip('/')
            parts = safe_name(name)
            if entry.is_dir() or set(parts) & (DROP_DIRS | {'venv', 'tools'}) or name.endswith(('.bat','.sh')):
                continue
            if name.endswith('.pyc'):
                wanted.add(name[:-1])
            else:
                files[name] = archive.read(entry)
    prefix = f'Python-{VERSION}/Lib/'
    with tarfile.open(source, 'r|xz') as archive:
        for member in archive:
            if member.isfile() and member.name.startswith(prefix):
                name = member.name[len(prefix):]
                if name in wanted:
                    files[name] = archive.extractfile(member).read()
                    wanted.remove(name)
    need(not wanted, '同版 CPython 源码缺少模块 '+', '.join(sorted(wanted)))
    with zipfile.ZipFile(dest,'w') as archive:
        for name in sorted(files):
            archive.writestr(zip_entry(name), files[name])
    check_stdlib(dest.read_bytes())


# Three runtime imports have the same directory name as the forbidden project
# tools. Keep their original wheel files verbatim and give their normal Python
# import names a local entry point. No global sys.path or import hook is needed.
PACKAGE_ENTRY = b'''from importlib.util import spec_from_file_location as _spec_for
from pathlib import Path as _Path
import sys as _sys

__file__ = str(_Path(__file__).with_name("_tool_modules") / "__init__.py")
__path__ = [str(_Path(__file__).parent)]
__spec__ = _spec_for(__name__, __file__, submodule_search_locations=__path__)
__package__, __loader__, __cached__ = __name__, __spec__.loader, __spec__.cached
__loader__.exec_module(_sys.modules[__name__])
'''


def relocate_library_packages(site):
    relocated = {}
    for name in LIBRARY_TOOLS:
        package = site/name
        target = package.with_name('_tool_modules')
        entry = package.with_suffix('.py')
        need((package/'__init__.py').is_file() and not target.exists() and not entry.exists(),
             f'依赖子包结构不符 {name}')
        package.rename(target)
        entry.write_bytes(PACKAGE_ENTRY)
        relocated[name] = target.relative_to(site).as_posix()
    return relocated


def installed_records(site, relocated):
    entry_hash = base64.urlsafe_b64encode(hashlib.sha256(PACKAGE_ENTRY).digest()).decode().rstrip('=')
    for record in site.glob('*.dist-info/RECORD'):
        with record.open(encoding='utf-8', newline='') as f:
            rows = list(csv.reader(f))
        with record.open('w',encoding='utf-8',newline='') as f:
            writer = csv.writer(f, lineterminator='\n')
            for row in rows:
                name = row[0]
                for package, target in relocated.items():
                    if name.startswith(package+'/'):
                        row[0] = target+name[len(package):]
                        if name == package+'/__init__.py':
                            writer.writerow([package+'.py','sha256='+entry_hash,len(PACKAGE_ENTRY)])
                        break
                path = site/row[0]
                if path.resolve().is_relative_to(site) and path.is_file():
                    writer.writerow(row)


def install_runtime(runtime, embed, source, pip, lock, wheels):
    runtime.mkdir()
    with zipfile.ZipFile(embed) as archive:
        for entry in archive.infolist():
            name = entry.filename
            need(len(safe_name(name)) == 1 and not entry.is_dir(), '嵌入式发行物应为平铺的 Windows 文件')
            if name not in ('python312.zip', 'python312._pth', 'python.cat'):
                (runtime/name).write_bytes(archive.read(entry))
        stdlib_from_source(io.BytesIO(archive.read('python312.zip')), source, runtime/'python312.zip')
    (runtime/'python312._pth').write_bytes(PTH.replace('\n','\r\n').encode('ascii'))
    site = runtime/'Lib/site-packages'
    run([*pip,'install','--no-index','--find-links',str(wheels),*PIP_TARGET,'--require-hashes','--no-compile',
         '--no-warn-script-location','--target',str(site),'-r',str(lock)])
    # Host-generated CLI scripts and C development headers aren't runtime imports.
    for path in (site/'bin',site/'Scripts',site/'include'):
        if path.is_dir():
            shutil.rmtree(path)
    for path in sorted(site.rglob('*'), reverse=True):
        if path.is_dir() and path.name.lower() in DROP_DIRS:
            shutil.rmtree(path)
        elif path.is_file() and path.suffix.lower() in ('.pyc','.pyo','.sh','.bat'):
            path.unlink()
    installed_records(site, relocate_library_packages(site))


def archive_tree(root, output):
    with zipfile.ZipFile(output, 'w') as archive:
        for path in [root, *sorted(root.rglob('*'))]:
            name = path.relative_to(root.parent).as_posix()
            info = zip_entry(name, path.is_dir())
            if path.is_dir():
                archive.writestr(info,b'')
            else:
                with path.open('rb') as src, archive.open(info,'w') as dst:
                    shutil.copyfileobj(src,dst)


def collect(offline):
    values, errors = [], []
    for fn in (lambda: python_archive(EMBED, offline), lambda: python_archive(STDLIB_SOURCE, offline),
               lambda: wheel_cache(offline)):
        try:
            values.append(fn())
        except (Invalid, OSError) as err:
            errors.append(str(err))
    need(not errors, '\n'.join(errors))
    return values


def assemble(binary, files, inputs):
    embed, source, dependencies = inputs
    destination = BASE/'dist'
    with tempfile.TemporaryDirectory(prefix='assemble-', dir=WORK) as tmp:
        stage = Path(tmp)/'dist'
        root = stage/TITLE
        root.mkdir(parents=True)
        for name, data in files.items():
            path = root/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        shutil.copyfile(binary, root/EXE)
        install_runtime(root/'runtime', embed, source, *dependencies)
        archive = stage/ZIP_NAME
        archive_tree(root, archive)
        audit(root, archive)
        old_zip = destination/archive.name
        if old_zip.is_file() and not old_zip.is_symlink() and sha_file(old_zip) == sha_file(archive):
            try:
                audit(destination/TITLE, old_zip)
            except (Invalid, OSError, zipfile.BadZipFile):
                pass  # Preserve the existing copy below, including any user data.
            else:
                print(f'重新构建的 ZIP 与已验证的发行物逐字节一致，SHA-256 {sha_file(archive)}')
                return
        # Rename the entire verified pair together. Preserve any existing dist,
        # including local user data if someone has already run that copy.
        previous = None
        if destination.exists():
            previous = Path(tempfile.mkdtemp(prefix='previous-', dir=WORK))/'dist'
            destination.rename(previous)
        try:
            stage.rename(destination)
        except OSError:
            if previous:
                previous.rename(destination)
            raise
        if previous:
            print(f'上次发行物保存在 {previous}')
    print(f'发行目录 {destination/TITLE}，ZIP {destination/ZIP_NAME}')


def main():
    # Only the Linux build takes a file lock. Source checks also run on Windows.
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('build','fetch','launcher'), nargs='?', default='build')
    parser.add_argument('--offline', action='store_true', help='只使用已准备的官方归档、依赖锁及 wheel')
    args = parser.parse_args()
    WORK.mkdir(exist_ok=True)
    CACHE.mkdir(exist_ok=True)
    with (WORK/'build.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        files = read_product()
        if args.action != 'fetch':
            binary = build_launcher()
        if args.action != 'launcher':
            inputs = collect(args.offline)
            if args.action == 'build':
                assemble(binary,files,inputs)


if __name__ == '__main__':
    try:
        main()
    except (Invalid, OSError, zipfile.BadZipFile, tarfile.TarError) as err:
        sys.exit(str(err))
