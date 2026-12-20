"""Audit the Windows release without extracting it or importing product code."""
import argparse
import base64
import csv
import hashlib
import io
import re
import stat
import struct
import sys
import zipfile
from collections import deque
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import compatible_tags, cpython_tags, parse_tag
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

BASE = Path(__file__).resolve().parent
SOURCE = BASE.parent / 'demo'
TITLE = 'Smart Document Extraction'
EXE = TITLE + '.exe'
ZIP_NAME = TITLE + '.zip'
VERSION = '3.12.10'
SITE = 'runtime/Lib/site-packages/'
PTH = 'python312.zip\n.\n..\nLib/site-packages\nimport site\n'
ROOT_FILES = ('.env.example', '.gitignore', 'main.py', 'demo.html', 'llm_gateway.py',
              'requirements.txt', 'README.md', 'ARCHITECTURE.md', 'OPTIMIZATION_NOTES.md')
MODULES = '''__init__ api_security batch_history data_writer database database_maintenance excel_layout file_storage generic_date_normalizer layout
generic_regex_rule_library llm_controller llm_gateway local_config model_endpoint model_limits model_usage parser
template_matching excel_template word_template storage_cleanup usage_reports result_revisions result_exports
revision_history revision_diffs result_pages revision_merge editor_settings result_quality quality_rules revision_windows
batch_duplicates duplicate_review duplicate_retention quality_index editor_html pdf_tables pdf_margins pdf_layout
embedded/__init__ embedded/docx_backend embedded/excel_backend embedded/pdf_backend
learning/__init__ learning/router learning/service unified/__init__ unified/application'''.split()
PRODUCT_FILES = (*ROOT_FILES, *(f'backend/{m}.py' for m in MODULES), 'learning_data/README.txt')
# Guard against flattening these local checks into the application manifest.
# Dependencies and the embedded standard library have their own file checks.
LOCAL_TEST_SCRIPTS = {'browser_smoke.py', 'browser_flow.js', 'browser_revisions.js', 'browser_batch.js',
                      'browser_fixtures.py', 'browser_quality.js', 'browser_duplicates.js', 'browser_template.js',
                      'browser_keys.py', 'browser_usability.js', 'browser_keyboard.js',
                      'browser_ime.js', 'browser_dpi.js',
                      'test_pdf_captions.py', 'test_pdf_headers.py', 'test_pdf_spans.py',
                      'test_batch_soak.py', 'test_office_golden.py',
                      'test_excel_formats.py', 'test_word_notes.py', 'test_business_benchmark.py',
                      'test_pdf_golden.py', 'test_pdf_margins.py', 'test_pdf_columns.py'}
# Public, blank deployment settings only. Compatibility aliases and parser tuning
# knobs are not template entries. Some have different semantics when set to "".
PUBLIC_SETTINGS = frozenset('''
A23_API_TOKEN A23_CORS_ORIGINS A23_LLM_ALLOWED_HOSTS HISTORY_FILE_DIR
A23_MAX_UPLOAD_BYTES A23_MAX_JSON_BYTES A23_MAX_BATCH_FILES A23_MAX_CONCURRENT_TASKS
A23_MODEL_MAX_CONCURRENCY A23_MODEL_MIN_INTERVAL_MS A23_MODEL_MAX_RETRIES
A23_DAILY_REQUEST_BUDGET A23_DAILY_TOKEN_BUDGET A23_BUDGET_WARNING_PERCENT A23_USAGE_RETENTION_DAYS
A23_TASK_TIMEOUT_SECONDS A23_BATCH_HISTORY_LIMIT A23_STORAGE_RETENTION_DAYS A23_TEMP_RETENTION_HOURS
A23_DATABASE_URL A23_SQLITE_TIMEOUT A23_REVISION_MAX_CHANGES A23_REVISION_HISTORY_LIMIT
A23_RESULT_PAGE_SIZE A23_QUALITY_PAGE_SIZE A23_QUALITY_CACHE_MIB
A23_DUPLICATE_EXPORT_MAX_ROWS A23_DUPLICATE_RETENTION_DAYS A23_DRAFT_RETENTION_DAYS A23_DRAFT_CAPACITY_KIB
DEEPSEEK_API_KEY KIMI_API_KEY OPENAI_API_KEY
'''.split())
REQUIREMENTS_LOCK = BASE / 'requirements-win312.lock'
WINDOWS_DEPENDENCIES = {'httptools', 'watchfiles', 'websockets', 'pyyaml', 'colorama', 'tzdata'}
IGNORE_SHA = '9a2c87657f6f430e92f63a2aefd4216cfd8ffd92e54d92ea46e6e3fe2e5a034d'
FROZEN_ZIP_SHA = '4edfb0b8db151e6ddc3ca9679d36da600b9bdfc1fd9b25221f9f14df8eb2eaf1'
REQUIRED_RUNTIME = ('python.exe', 'python3.dll', 'python312.dll', 'python312.zip', 'python312._pth',
                    '_asyncio.pyd', '_overlapped.pyd', '_socket.pyd', 'select.pyd', '_queue.pyd',
                    '_sqlite3.pyd', 'sqlite3.dll', '_ssl.pyd', 'unicodedata.pyd')
TARGET_TAGS = set(cpython_tags((3, 12), ['cp312'], ['win_amd64'])) | set(compatible_tags((3, 12), 'cp312', ['win_amd64']))
TARGET_ENV = dict(implementation_name='cpython', implementation_version=VERSION, os_name='nt',
                  platform_machine='AMD64', platform_python_implementation='CPython', platform_release='10',
                  platform_system='Windows', platform_version='10.0.19045', python_full_version=VERSION,
                  python_version='3.12', sys_platform='win32')
BLOCK_DIRS = {'.git', '.github', '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache',
              'test', 'tests', 'tools', 'test_files', 'debug_logs', 'batch_summaries', 'venv', '.venv',
              '.cache', 'cache', 'build', 'dist', 'wheels', 'wheelhouse', 'go-build', 'windows-pack',
              'qa-a23', '.agents', '.codex', '.aws', '.a23-temp'}
LIBRARY_TOOLS = ('pandas/core/tools', 'langchain_core/tools', 'langchain_openai/tools')
SECRET = re.compile(rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\bsk-[A-Za-z0-9_-]{24,}|\bgh[pousr]_[A-Za-z0-9]{32,}|\bAKIA[A-Z0-9]{16}\b|(?:https?|socks5h?)://[\w.%+-]+:[\w.%+-]+@', re.I)


class Invalid(ValueError):
    pass


def need(ok, message):
    if not ok:
        raise Invalid(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def source_text_digest(data):
    """Match the tracked LF baseline after Git checks out a text file as CRLF."""
    return digest(data.replace(b'\r\n', b'\n'))


def target_requirements(data):
    """Interpret direct markers for the embedded interpreter, not the build host."""
    for line in data.decode('utf-8').splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        try:
            req = Requirement(line)
        except ValueError:
            raise Invalid('requirements.txt 含无效的依赖声明') from None
        need(not req.url, '依赖必须来自 PyPI')
        if not req.marker or req.marker.evaluate(dict(TARGET_ENV, extra='')):
            yield req


def check_requirements_lock(requirements, lock):
    """Check the shipped Windows lock without resolving dependencies or loading wheels."""
    lines = lock.splitlines()
    need(lines and lines[0] == f'# CPython {VERSION} / Windows amd64 / PyPI wheel SHA-256',
         'Windows 依赖锁目标平台或 Python 版本不符')
    headers = [line for line in lines if line.startswith('# requirements.txt sha256 ')]
    need(headers == ['# requirements.txt sha256 ' + source_text_digest(requirements)],
         'Windows 依赖锁与 requirements.txt 不匹配')
    pinned = {}
    for line in lines:
        if not line or line.startswith('#'):
            continue
        match = re.fullmatch(r'([a-z0-9](?:[a-z0-9._-]*[a-z0-9])?)==(\S+) --hash=sha256:[0-9a-f]{64}',
                             line, re.ASCII)
        need(match, 'Windows 依赖锁必须固定版本和 wheel 的 SHA-256')
        name = canonicalize_name(match[1])
        need(name not in pinned, f'Windows 依赖锁重复 {name}')
        try:
            pinned[name] = Version(match[2])
        except InvalidVersion:
            raise Invalid(f'Windows 依赖锁版本无效 {name}') from None
    need(WINDOWS_DEPENDENCIES <= pinned.keys() and 'uvloop' not in pinned, 'Windows 平台依赖不完整')
    for req in target_requirements(requirements):
        name = canonicalize_name(req.name)
        need(name in pinned and req.specifier.contains(pinned[name], prereleases=True),
             f'Windows 依赖锁缺少符合要求的版本 {name}')
    return pinned


def safe_name(name):
    parts = name.split('/')
    need(all(p and p not in ('.', '..') and not p.endswith((' ', '.')) and
             not re.search(r'[\\:"<>|?*\x00-\x1f\ud800-\udfff]', p) and
             not re.fullmatch(r'(?:CON|NUL|AUX|PRN|CONIN\$|CONOUT\$|(?:LPT|COM)[1-9¹²³]) *(?:\..*)?', p, re.I)
             for p in parts), '路径不是 Windows 安全的相对路径')
    return parts


def check_path(name):
    parts = safe_name(name.lower())
    for part in parts:
        need(part not in BLOCK_DIRS, f'违禁目录 {name}')
    leaf = parts[-1]
    need(not (leaf.startswith(('.a23_token', '..a23_token.', 'a23_llm_config.local.json', '.a23_llm_config.local.json'))
              or '.local.json' in leaf or '.db' in leaf or re.search(r'\.sqlite(?:3)?(?:$|[-.])', leaf)
              or (leaf.startswith('.env') and name != '.env.example')
              or leaf.endswith(('-wal', '-shm', '.log', '.pyc', '.pyo', '.whl', '.go', '.bat', '.sh', '.tmp', '.lock',
                                '_raw_llm.txt'))
              or re.search(r'(?:^|[-_.])qa[-_.].*(?:report|报告)|(?:report|报告)[-_.].*qa(?:[-_.]|$)', leaf)
              or re.search(r'\.so(?:\.|$)', leaf) or leaf in {'pyvenv.cfg', 'go.mod', 'go.sum', 'pip.ini',
                  'pip.conf', 'uv.toml', '.netrc', '.pypirc', 'direct_url.json'}), f'违禁文件 {name}')
    if parts[0] == 'learning_data':
        need(name in ('learning_data', 'learning_data/README.txt'), '发现学习数据')
    return parts


def check_pe(data, name, console=False):
    need(len(data) >= 64 and data[:2] == b'MZ', f'无效 DOS 头 {name}')
    offset = struct.unpack_from('<I', data, 60)[0]
    need(64 <= offset <= len(data)-96 and data[offset:offset+4] == b'PE\0\0', f'无效 PE 头 {name}')
    machine, sections = struct.unpack_from('<HH', data, offset+4)
    optional, flags = struct.unpack_from('<HH', data, offset+20)
    magic = struct.unpack_from('<H', data, offset+24)[0]
    need(machine == 0x8664 and magic == 0x20b and sections > 0 and optional >= 112 and
         offset+24+optional+40*sections <= len(data) and flags & 2, f'不是 Windows amd64 PE32+ {name}')
    if console:
        need(struct.unpack_from('<H', data, offset+24+68)[0] == 3 and not flags & 0x2000,
             f'不是控制台 EXE {name}')


def product_checks(files):
    need(set(files) == set(PRODUCT_FILES), '产品文件与清单不符')
    template = files['.env.example'].replace(b'\r\n', b'\n').removesuffix(b'\n').split(b'\n')
    expected = {(key + '=').encode('ascii') for key in PUBLIC_SETTINGS}
    need(len(template) == len(expected) and set(template) == expected,
         '.env.example 必须包含且仅包含公开配置项，每项留空并只出现一次')
    need(source_text_digest(files['.gitignore']) == IGNORE_SHA, '.gitignore 与初始规则不同')
    need(re.findall(r'<title>(.*?)</title>', files['demo.html'].decode(), re.I | re.S) == [TITLE], '页面标题不符')
    need(files['README.md'].decode().splitlines()[0] == '# ' + TITLE, 'README 主标题不符')
    for name in ('README.md', 'ARCHITECTURE.md', 'OPTIMIZATION_NOTES.md', 'learning_data/README.txt'):
        need(not re.search(r'[\u3400-\u9fff]', files[name].decode()), f'英文发行说明含中文 {name}')
    for name in PRODUCT_FILES:
        need(not SECRET.search(files[name]), f'产品文件中发现疑似凭据 {name}')


def read_product():
    # Discover omissions, never use discovered files as the release allowlist.
    need(len({name.casefold() for name in PRODUCT_FILES}) == len(PRODUCT_FILES), '产品清单含重复路径')
    need(not LOCAL_TEST_SCRIPTS.intersection(PurePosixPath(name).name.casefold() for name in PRODUCT_FILES),
         '产品清单含本地测试脚本')
    modules = {path.relative_to(SOURCE).as_posix() for path in (SOURCE/'backend').rglob('*.py')}
    modules.update(path.name for path in SOURCE.glob('*.py'))
    mismatch = modules ^ {name for name in PRODUCT_FILES if name.endswith('.py')}
    need(not mismatch, '产品清单与 Python 源码不一致 ' + ', '.join(sorted(mismatch)))
    files = {}
    for name in PRODUCT_FILES:
        check_path(name)
        path = SOURCE / name
        need(path.resolve() == path and path.is_file(), f'产品文件缺失或为链接 {name}')
        files[name] = path.read_bytes()
    product_checks(files)
    return files


def check_stdlib(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names, seen = set(), set()
        for entry in archive.infolist():
            need(entry.orig_filename == entry.filename, '标准库归档含截断或被改写的路径')
            name = entry.filename.removesuffix('/')
            check_path(name)
            need(name.casefold() not in seen, '标准库归档含重复路径')
            seen.add(name.casefold())
            names.add(name)
        need({'encodings/__init__.py','asyncio/__init__.py','sqlite3/__init__.py','json/__init__.py'} <= names,
             '标准库缺少启动模块')
        need(archive.testzip() is None, '标准库 CRC 错误')


def original_runtime():
    pins = {}
    seen = set()
    for line in (BASE/'runtime-win312.sha256').read_text(encoding='ascii').splitlines():
        checksum, _, name = line.partition('  ')
        need(re.fullmatch('[0-9a-f]{64}',checksum) and len(safe_name(name)) == 1, 'CPython 文件摘要清单无效')
        need(name.casefold() not in seen, 'CPython 文件摘要清单含重复文件')
        seen.add(name.casefold())
        pins['runtime/'+name] = checksum
    required = set(REQUIRED_RUNTIME) - {'python312._pth', 'python312.zip'}
    need(all('runtime/'+name in pins for name in required), 'CPython 文件摘要清单缺少必需文件')
    return pins


def verify_dependencies(metadata, wheels, requirements, *, lock=None):
    installed = {}
    for directory, msg in metadata.items():
        name = canonicalize_name(msg['Name'] or '')
        need(name and name not in installed and directory in wheels, '发行元数据重复或缺少 WHEEL')
        tags = set().union(*(parse_tag(t) for t in wheels[directory].get_all('Tag', [])))
        need(bool(tags & TARGET_TAGS), f'wheel 标签与 CPython Windows amd64 不符 {name}')
        version = Version(msg['Version'])
        if msg['Requires-Python']:
            need(SpecifierSet(msg['Requires-Python']).contains(VERSION), f'依赖不支持 CPython {VERSION} {name}')
        installed[name] = version, [Requirement(s) for s in msg.get_all('Requires-Dist', [])]
    need(metadata.keys() == wheels.keys(), 'WHEEL 和 METADATA 不配对')
    queue = deque(target_requirements(requirements))
    checked = set()
    while queue:
        req = queue.popleft()
        name = canonicalize_name(req.name)
        need(name in installed, f'缺少 Windows 依赖 {name}')
        version, deps = installed[name]
        need(req.specifier.contains(version, prereleases=True), f'依赖版本不符合约束 {req.name}')
        for extra in {''} | req.extras:
            if (name, extra) in checked:
                continue
            checked.add((name, extra))
            env = dict(TARGET_ENV, extra=extra)
            queue.extend(dep for dep in deps if not dep.marker or dep.marker.evaluate(env))
    need(set(installed) == {name for name, _ in checked}, '含依赖闭包以外的包')
    need(WINDOWS_DEPENDENCIES <= installed.keys()
         and 'uvloop' not in installed, 'Windows 平台依赖不完整')
    if lock is not None:
        pinned = check_requirements_lock(requirements, lock)
        need(installed.keys() == pinned.keys(), 'Windows 已安装依赖与锁定清单不符')
        for name, (version, _) in installed.items():
            need(version == pinned[name], f'Windows 已安装版本与依赖锁不符 {name}')
    return len(installed)


def check_records(records, hashes):
    listed = set()
    for directory, data in records.items():
        for row in csv.reader(io.StringIO(data.decode('utf-8'))):
            need(len(row) == 3, '无效的 wheel RECORD')
            name, checksum, _ = row
            safe_name(name)
            path = SITE + name
            need(path in hashes, f'wheel 缺少登记文件 {name}')
            if checksum:
                actual = base64.urlsafe_b64encode(bytes.fromhex(hashes[path])).decode().rstrip('=')
                need(checksum == 'sha256='+actual, f'wheel 文件摘要不符 {name}')
            else:
                need(path == directory+'/RECORD', f'wheel 文件缺少摘要 {name}')
            listed.add(path)
    extra = {n for n in hashes if n.startswith(SITE)} - listed
    need(not extra, 'site-packages 含未登记的文件 '+', '.join(sorted(extra)[:6]))


def inspect(entries, source):
    hashes, dirs, seen, meta, wheels, records = {}, set(), set(), {}, {}, {}
    pins = original_runtime()
    for name, is_dir, read in entries:
        check_path(name)
        need(name.casefold() not in seen, f'重复路径或大小写冲突 {name}')
        seen.add(name.casefold())
        if is_dir:
            need(name == 'runtime' or name.startswith('runtime/') or any(f.startswith(name+'/') for f in PRODUCT_FILES), f'额外目录 {name}')
            if name.startswith('runtime/'):
                need(name == 'runtime/Lib' or (name+'/').startswith(SITE), f'运行时含额外目录 {name}')
            dirs.add(name)
            continue
        need(name in source or name == EXE or name.startswith('runtime/'), f'额外文件 {name}')
        if name.startswith('runtime/') and not name.startswith(SITE):
            need(name in pins or name in ('runtime/python312._pth','runtime/python312.zip'), f'嵌入式运行时含额外文件 {name}')
        data = read()
        hashes[name] = digest(data)
        need(not data.startswith(b'\x7fELF'), f'存在 Linux ELF {name}')
        if name in pins:
            need(hashes[name] == pins[name], f'CPython 文件与官方嵌入式归档不同 {name}')
        if name in source:
            need(data == source[name], f'产品文件不同于工作目录 {name}')
        if name.lower().endswith(('.pyd', '.dll', '.exe')):
            check_pe(data, name, console=name == EXE or name == 'runtime/python.exe')
        if name == 'runtime/python312._pth':
            need(data.decode().splitlines() == PTH.splitlines(), '._pth 内容不符')
        if name == 'runtime/python312.zip':
            check_stdlib(data)
        if name.endswith(('.dist-info/METADATA', '.dist-info/WHEEL')):
            need(name.startswith(SITE), '依赖元数据位置错误')
            target = meta if name.endswith('/METADATA') else wheels
            target[name.rsplit('/',1)[0]] = BytesParser().parsebytes(data, headersonly=True)
        if name.endswith('.dist-info/RECORD'):
            records[name.rsplit('/',1)[0]] = data
    missing = sorted((set(source) | {EXE} | pins.keys() | {'runtime/'+f for f in REQUIRED_RUNTIME}) - hashes.keys())
    need(not missing, '缺少必需文件 ' + ', '.join(missing))
    for name in ('uvicorn', 'pandas', 'fastapi', 'langchain_core', 'openai', 'pdfplumber'):
        need(SITE + name + '/__init__.py' in hashes, f'缺少依赖入口 {name}')
    for pkg in ('numpy','pandas','pydantic_core','httptools','watchfiles','jiter'):
        need(any(n.startswith(SITE+pkg+'/') and n.endswith('.pyd') for n in hashes), f'缺少本机扩展 {pkg}')
    for package in LIBRARY_TOOLS:
        parent = package.rsplit('/',1)[0]
        need(SITE+package+'.py' in hashes and SITE+parent+'/_tool_modules/__init__.py' in hashes,
             f'缺少依赖子包 {package}')
    for path in hashes:
        need(not any(str(p) in hashes for p in PurePosixPath(path).parents), '文件与目录重名')
    # A refreshed local resolution can be built without a shipped lock. In
    # that mode pip verifies the generated hashes and we still check closure.
    lock = REQUIREMENTS_LOCK.read_text(encoding='utf-8') if REQUIREMENTS_LOCK.exists() else None
    count = verify_dependencies(meta, wheels, source['requirements.txt'], lock=lock)
    need(meta.keys() == records.keys(), '依赖缺少 wheel RECORD')
    check_records(records, hashes)
    return hashes, dirs, count


def directory_entries(root):
    need(root.name == TITLE and root.is_dir() and not root.is_symlink(), '缺少发行目录或目录名不符')
    for path in sorted(root.rglob('*')):
        need(not path.is_symlink() and (path.is_dir() or path.is_file()), '目录中含链接或特殊文件')
        yield path.relative_to(root).as_posix(), path.is_dir(), path.read_bytes


def archive_entries(archive):
    need(TITLE+'/' in archive.namelist(), 'ZIP 缺少顶层目录条目')
    root_count = 0
    for info in archive.infolist():
        # zipfile can truncate at NUL or silently turn backslashes into slashes.
        need(info.orig_filename == info.filename, 'ZIP 含截断或被改写的路径')
        mode = info.external_attr >> 16
        need(stat.S_IFMT(mode) in (0, stat.S_IFREG, stat.S_IFDIR) and not info.flag_bits & 1, 'ZIP 含链接、特殊文件或加密条目')
        need(info.filename.startswith(TITLE+'/'), 'ZIP 顶层目录名不符')
        if info.filename == TITLE+'/':
            root_count += 1
            continue
        name = info.filename[len(TITLE)+1:].removesuffix('/')
        yield name, info.is_dir(), lambda i=info: archive.read(i)
    need(root_count == 1, 'ZIP 顶层目录重复')


def audit(directory, archive_path, *, require_frozen=False):
    source = read_product()
    archive_ok = archive_path.name == ZIP_NAME and not archive_path.is_symlink() and archive_path.is_file()
    if archive_ok and require_frozen:
        with archive_path.open('rb') as stream:
            need(hashlib.file_digest(stream, 'sha256').hexdigest() == FROZEN_ZIP_SHA,
                 '便携 ZIP 的 SHA-256 与冻结基线不符')
    results = []
    failures = []
    for label, path in [('目录', directory), ('ZIP', archive_path)]:
        try:
            if label == '目录':
                result = inspect(directory_entries(path), source)
            else:
                need(archive_ok, '缺少 ZIP 或压缩包名不符')
                with zipfile.ZipFile(path) as archive:
                    result = inspect(archive_entries(archive), source)
            results.append(result)
            print(f'{label}合规，{len(result[0])} 个文件，{result[2]} 个依赖')
        except (Invalid, OSError, zipfile.BadZipFile, UnicodeError) as err:
            failures.append(f'{label}校验失败，{err}')
    need(not failures, '；'.join(failures))
    need(results[0] == results[1], '目录与 ZIP 的目录表、文件字节或依赖清单不一致')
    print('目录和 ZIP 的逐文件 SHA-256 一致，违禁项 0。')
    return results[0]


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dist', type=Path, default=BASE/'dist')
    args = parser.parse_args()
    try:
        audit(args.dist/TITLE, args.dist/ZIP_NAME, require_frozen=args.dist.resolve() == BASE/'dist')
    except (Invalid, OSError) as err:
        sys.exit(str(err))
