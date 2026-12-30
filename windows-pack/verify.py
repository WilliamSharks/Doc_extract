"""Audit a Windows release, run the source preflight, validate evidence or compare local reports."""
import argparse
import base64
import csv
import hashlib
import io
import json
import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import deque
from contextlib import contextmanager, nullcontext
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from statistics import median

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
ROOT_FILES = ('.env.example', '.gitignore', 'main.py', 'demo.html', 'pdf-tools.html', 'llm_gateway.py',
              'requirements.txt', 'README.md', 'ARCHITECTURE.md', 'OPTIMIZATION_NOTES.md')
MODULES = '''__init__ api_security batch_history data_writer database database_maintenance excel_layout file_storage finance generic_date_normalizer layout
generic_regex_rule_library html_text_flow llm_controller llm_gateway local_config model_endpoint model_limits model_usage parser prose_batch value_references
template_matching template_hints template_normalization extraction extraction_cache requirement_filters structured_input pdf_review pdf_prose pdf_text_flow excel_template word_template storage_cleanup storage_errors sqlite_recovery data_snapshot snapshot_archive
usage_reports result_revisions result_exports pdf_tool_common pdf_tool_inspect pdf_tools pdf_pages pdf_page_objects pdf_marks pdf_compression
pdf_office pdf_office_compat pdf_office_import pdf_print_slides pdf_print_word pdf_scan_quality
revision_history revision_diffs result_pages revision_merge editor_settings result_quality quality_rules revision_windows
batch_duplicates duplicate_review duplicate_retention quality_index editor_html pdf_tables pdf_table_layout pdf_table_styles pdf_margins pdf_layout
excel_segments embedded/__init__ embedded/docx_backend embedded/excel_backend embedded/pdf_backend
learning/__init__ learning/router learning/service unified/__init__ unified/application'''.split()
PRODUCT_FILES = (*ROOT_FILES, *(f'backend/{m}.py' for m in MODULES), 'learning_data/README.txt')
# Prevent flattened tests and tools even if those source directories are absent.
# Apply this only to the product manifest. Wheels may use the same basenames.
LOCAL_TEST_SCRIPTS = {'isolated_runtime.py', 'local_autoconfig_ui.cjs', 'local_http_smoke.cjs',
                      'review_fixture.cjs', 'extraction_cache_ui.cjs', 'benchmark_core.py'}
# Exclude flattened browser scripts, financial fixtures (including versioned
# copies for upgrade tests) and local tracing benchmarks.
LOCAL_TEST_PREFIXES = ('test_', 'browser_', 'finance_cases.', 'finance_cases_', 'trace-10k.',
                       'trace-50k.', 'trace-lru.', 'trace-complex.', 'trace-history.', 'trace-disk.')
# Public, blank deployment settings only. Compatibility aliases and parser tuning
# knobs are not template entries. Some have different semantics when set to "".
PUBLIC_SETTINGS = frozenset('''
A23_API_TOKEN A23_CORS_ORIGINS A23_LLM_ALLOWED_HOSTS HISTORY_FILE_DIR
A23_MAX_UPLOAD_BYTES A23_MAX_JSON_BYTES A23_MAX_BATCH_FILES A23_MAX_CONCURRENT_TASKS
A23_MODEL_MAX_CONCURRENCY A23_MODEL_MIN_INTERVAL_MS A23_MODEL_MAX_RETRIES A23_MODEL_KEEPALIVE
A23_DAILY_REQUEST_BUDGET A23_DAILY_TOKEN_BUDGET A23_BUDGET_WARNING_PERCENT A23_USAGE_RETENTION_DAYS
A23_TASK_TIMEOUT_SECONDS A23_BATCH_HISTORY_LIMIT A23_STORAGE_RETENTION_DAYS A23_TEMP_RETENTION_HOURS
A23_DATABASE_URL A23_SQLITE_TIMEOUT A23_REVISION_MAX_CHANGES A23_REVISION_HISTORY_LIMIT
A23_RESULT_PAGE_SIZE A23_QUALITY_PAGE_SIZE A23_QUALITY_CACHE_MIB
A23_COMPACT_ROWS A23_EXTRACTION_CACHE A23_EXTRACTION_CACHE_TTL_SECONDS
A23_EXTRACTION_CACHE_MAX_ENTRIES A23_EXTRACTION_CACHE_MIB A23_EXTRACTION_CACHE_VERSION
A23_DUPLICATE_EXPORT_MAX_ROWS A23_DUPLICATE_RETENTION_DAYS A23_DRAFT_RETENTION_DAYS A23_DRAFT_CAPACITY_KIB
DEEPSEEK_API_KEY KIMI_API_KEY OPENAI_API_KEY
'''.split())
REQUIREMENTS_LOCK = BASE / 'requirements-win312.lock'
WINDOWS_DEPENDENCIES = {'httptools', 'watchfiles', 'websockets', 'pyyaml', 'colorama', 'tzdata'}
IGNORE_SHA = '9a2c87657f6f430e92f63a2aefd4216cfd8ffd92e54d92ea46e6e3fe2e5a034d'
FROZEN_ZIP_SHA = '4edfb0b8db151e6ddc3ca9679d36da600b9bdfc1fd9b25221f9f14df8eb2eaf1'
# All unchanged files from the pinned CPython 3.12.10 amd64 embed archive.
# The builder omits python.cat and generates its own stdlib and search path.
ORIGINAL_RUNTIME = '''LICENSE.txt _asyncio.pyd _bz2.pyd _ctypes.pyd _decimal.pyd _elementtree.pyd
_hashlib.pyd _lzma.pyd _msi.pyd _multiprocessing.pyd _overlapped.pyd _queue.pyd _socket.pyd
_sqlite3.pyd _ssl.pyd _uuid.pyd _wmi.pyd _zoneinfo.pyd libcrypto-3.dll libffi-8.dll libssl-3.dll
pyexpat.pyd python.exe python3.dll python312.dll pythonw.exe select.pyd sqlite3.dll unicodedata.pyd
vcruntime140.dll vcruntime140_1.dll winsound.pyd'''.split()
REQUIRED_RUNTIME = (*ORIGINAL_RUNTIME, 'python312.zip', 'python312._pth')
TARGET_TAGS = set(cpython_tags((3, 12), ['cp312'], ['win_amd64'])) | set(compatible_tags((3, 12), 'cp312', ['win_amd64']))
TARGET_ENV = dict(implementation_name='cpython', implementation_version=VERSION, os_name='nt',
                  platform_machine='AMD64', platform_python_implementation='CPython', platform_release='10',
                  platform_system='Windows', platform_version='10.0.19045', python_full_version=VERSION,
                  python_version='3.12', sys_platform='win32')
BLOCK_DIRS = {'.git', '.github', '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache',
              'test', 'tests', 'tools', 'test_files', 'debug_logs', 'batch_summaries', 'venv', '.venv',
              '.cache', 'cache', 'build', 'dist', 'wheels', 'wheelhouse', 'go-build', 'windows-pack',
              'qa-a23', '.agents', '.codex', '.aws', '.a23-temp', '.a23-snapshots'}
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
        need(part not in BLOCK_DIRS and not part.startswith(('.a23-snapshot-', '.a23-restore-')), f'违禁目录 {name}')
    leaf = parts[-1]
    need(not (leaf.startswith(('.a23_token', '..a23_token.', 'a23_llm_config.local.json', '.a23_llm_config.local.json'))
              or '.local.json' in leaf or '.db' in leaf or re.search(r'\.sqlite(?:3)?(?:$|[-.])', leaf)
              or re.fullmatch(r'installment[_-]audit(?:-v\d+(?:-draft)?)?(?: \(\d+\))?\.(?:csv|json)', leaf)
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
    need(files['README.md'].decode().splitlines()[:1] == ['# ' + TITLE], 'README 主标题不符')
    for name in ('README.md', 'ARCHITECTURE.md', 'OPTIMIZATION_NOTES.md', 'learning_data/README.txt'):
        need(not re.search(r'[\u3400-\u9fff]', files[name].decode()), f'英文发行说明含中文 {name}')
    for name in PRODUCT_FILES:
        need(not SECRET.search(files[name]), f'产品文件中发现疑似凭据 {name}')


def read_product():
    # Discover omissions, never use discovered files as the release allowlist.
    need(len({name.casefold() for name in PRODUCT_FILES}) == len(PRODUCT_FILES), '产品清单含重复路径')
    for name in PRODUCT_FILES:
        leaf = PurePosixPath(name).name.casefold()
        need(leaf not in LOCAL_TEST_SCRIPTS and not leaf.startswith(LOCAL_TEST_PREFIXES),
             f'产品清单含本地测试脚本或样本 {name}')
    modules = {path.relative_to(SOURCE).as_posix() for path in (SOURCE/'backend').rglob('*.py')}
    modules.update(path.name for path in SOURCE.glob('*.py'))
    expected = modules | {name for name in ROOT_FILES if not name.endswith('.py')} | {'learning_data/README.txt'}
    mismatch = expected ^ set(PRODUCT_FILES)
    need(not mismatch, '产品清单与源码不一致 ' + ', '.join(sorted(mismatch)))
    files = {}
    for name in PRODUCT_FILES:
        check_path(name)
        path = SOURCE / name
        need(path.resolve() == path and path.is_file(), f'产品文件缺失或为链接 {name}')
        files[name] = path.read_bytes()
    product_checks(files)
    return files


def _zip_member(info):
    # zipfile can truncate at NUL or silently turn backslashes into slashes.
    need(info.filename and info.orig_filename == info.filename, 'ZIP 含空白、截断或被改写的路径')
    directory = info.is_dir()
    kind = stat.S_IFMT(info.external_attr >> 16)
    need(kind in (0, stat.S_IFDIR if directory else stat.S_IFREG)
         and not info.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT and not info.flag_bits & 1,
         'ZIP 含链接、特殊文件、加密条目或类型冲突')
    need(not directory or info.file_size == 0, 'ZIP 目录条目含数据')
    need(directory or not info.external_attr & 0x10, 'ZIP 文件带有目录属性')


def _register_path(seen, name, directory):
    """Also check implicit parent directories, in either archive order."""
    key = name.casefold()
    # None marks an implied directory until its explicit entry, if any.
    need(key not in seen or (directory and seen[key] == (name, None)),
         f'重复路径或大小写冲突 {name}')
    seen[key] = (name, directory)
    parent = name
    while '/' in parent:
        parent = parent.rsplit('/', 1)[0]
        original, kind = seen.setdefault(parent.casefold(), (parent, None))
        need(original == parent and kind is not False, f'文件与目录重名或大小写冲突 {name}')


def check_stdlib(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names, seen = set(), {}
        for entry in archive.infolist():
            _zip_member(entry)
            name = entry.filename.removesuffix('/')
            check_path(name)
            _register_path(seen, name, entry.is_dir())
            if not entry.is_dir():
                names.add(name)
        need({'encodings/__init__.py','asyncio/__init__.py','sqlite3/__init__.py','json/__init__.py'} <= names,
             '标准库缺少启动模块')
        need(archive.testzip() is None, '标准库 CRC 错误')


def original_runtime(text=None):
    pins = {}
    seen = set()
    if text is None:
        text = (BASE/'runtime-win312.sha256').read_text(encoding='ascii')
    for line in text.splitlines():
        checksum, _, name = line.partition('  ')
        need(re.fullmatch('[0-9a-f]{64}',checksum) and len(safe_name(name)) == 1, 'CPython 文件摘要清单无效')
        need(name.casefold() not in seen, 'CPython 文件摘要清单含重复文件')
        seen.add(name.casefold())
        pins['runtime/'+name] = checksum
    need(pins.keys() == {'runtime/'+name for name in ORIGINAL_RUNTIME}, 'CPython 文件摘要清单与嵌入式运行时不符')
    return pins


def verify_dependencies(metadata, wheels, requirements, *, lock=None):
    installed = {}
    for directory, msg in metadata.items():
        need(len(msg.get_all('Name', [])) == len(msg.get_all('Version', [])) == 1
             and len(msg.get_all('Requires-Python', [])) <= 1, '依赖元数据缺失或重复')
        name = canonicalize_name(msg['Name'])
        need(name and name not in installed and directory in wheels, '发行元数据重复或缺少 WHEEL')
        try:
            tags = set().union(*(parse_tag(t) for t in wheels[directory].get_all('Tag', [])))
            version = Version(msg['Version'])
            python = SpecifierSet(msg['Requires-Python'] or '')
            dependencies = [Requirement(s) for s in msg.get_all('Requires-Dist', [])]
        except ValueError:
            raise Invalid(f'依赖版本、标签或元数据无效 {name}') from None
        need(bool(tags & TARGET_TAGS), f'wheel 标签与 CPython Windows amd64 不符 {name}')
        need(python.contains(VERSION), f'依赖不支持 CPython {VERSION} {name}')
        installed[name] = version, dependencies
    need(metadata.keys() == wheels.keys(), 'WHEEL 和 METADATA 不配对')
    queue = deque(target_requirements(requirements))
    checked = set()
    while queue:
        req = queue.popleft()
        need(not req.url, '依赖必须来自 PyPI')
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


def _record_rows(data):
    try:
        yield from csv.reader(io.StringIO(data.decode('utf-8')), strict=True)
    except (csv.Error, UnicodeError):
        raise Invalid('无效的 wheel RECORD') from None


def check_records(records, hashes, *, sizes=None):
    listed = set()
    for directory, data in records.items():
        owned = set()
        for row in _record_rows(data):
            need(len(row) == 3, '无效的 wheel RECORD')
            name, checksum, size = row
            safe_name(name)
            path = SITE + name
            need(path in hashes, f'wheel 缺少登记文件 {name}')
            need(path not in owned, f'wheel 重复登记文件 {name}')
            if size:
                need(size.isascii() and size.isdecimal() and (sizes is None or size == str(sizes[path])),
                     f'wheel 文件大小不符 {name}')
            if checksum:
                actual = base64.urlsafe_b64encode(bytes.fromhex(hashes[path])).decode().rstrip('=')
                need(checksum == 'sha256='+actual, f'wheel 文件摘要不符 {name}')
            else:
                need(path == directory+'/RECORD', f'wheel 文件缺少摘要 {name}')
            owned.add(path)
        need(directory + '/RECORD' in owned, 'wheel RECORD 缺少自身登记')
        listed.update(owned)
    extra = {n for n in hashes if n.startswith(SITE)} - listed
    need(not extra, 'site-packages 含未登记的文件 '+', '.join(sorted(extra)[:6]))


def inspect(entries, source):
    hashes, dirs, seen, meta, wheels, records = {}, set(), {}, {}, {}, {}
    sizes = {}
    pins = original_runtime()
    for name, is_dir, read in entries:
        check_path(name)
        _register_path(seen, name, is_dir)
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
        sizes[name] = len(data)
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
    # A refreshed local resolution can be built without a shipped lock. In
    # that mode pip verifies the generated hashes and we still check closure.
    lock = REQUIREMENTS_LOCK.read_text(encoding='utf-8') if REQUIREMENTS_LOCK.exists() else None
    count = verify_dependencies(meta, wheels, source['requirements.txt'], lock=lock)
    need(meta.keys() == records.keys(), '依赖缺少 wheel RECORD')
    check_records(records, hashes, sizes=sizes)
    return hashes, dirs, count


def directory_entries(root):
    def is_directory(path):
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        need((directory or stat.S_ISREG(info.st_mode))
             and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
             '目录中含链接或特殊文件')
        return directory

    # Check every child before descending. Windows junctions are not symlinks.
    need(root.name == TITLE and root.is_dir() and is_directory(root), '缺少发行目录或目录名不符')
    pending = [root]
    while pending:
        for path in sorted(pending.pop().iterdir()):
            directory = is_directory(path)
            if directory:
                pending.append(path)
            yield path.relative_to(root).as_posix(), directory, path.read_bytes


def archive_entries(archive):
    need(TITLE+'/' in archive.namelist(), 'ZIP 缺少顶层目录条目')
    root_count = 0
    for info in archive.infolist():
        _zip_member(info)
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


# Name cases explicitly. Avoid discovery, loopback servers and tests of this
# command itself. A removed/renamed baseline case must fail.
OFFLINE_CASES = (
    'tests.test_pack_consistency.WindowsPackConsistencyTests.test_product_imports_have_windows_distributions',
    'tests.test_pack_consistency.WindowsPackConsistencyTests.test_windows_metadata_matches_lock_and_target_markers_without_wheels',
    'tests.test_pack_consistency.WindowsPackConsistencyTests.test_wheel_record_checks_sizes_hashes_and_own_registration',
    'tests.test_pack_consistency.WindowsPackConsistencyTests.test_public_settings_match_application_literals_and_provider_keys',
    'tests.test_pack_consistency.WindowsPackConsistencyTests.test_original_runtime_pins_and_private_data_exclusions',
    'tests.test_pack_consistency.WindowsPackConsistencyTests.test_docs_agree_with_source_and_windows_entry_points',
    'tests.test_batch1_security.SecurityRegressionTests.test_offline_guard_allows_event_loop_but_blocks_model_connections',
    'tests.test_batch1_security.SecurityRegressionTests.test_every_registered_api_requires_authentication_before_body_parsing',
    'tests.test_batch1_security.SecurityRegressionTests.test_upload_files_downloads_and_deletes_in_one_directory',
    'tests.test_security_boundaries.SecurityBoundaryTests.test_private_headers_and_ambiguous_credentials_on_all_apps',
    'tests.test_security_boundaries.SecurityBoundaryTests.test_history_rejects_aliases_debug_and_internal_paths_and_downloads_are_passive',
    'tests.test_output_safety.OutputSafetyTests.test_csv_prefixes_preserve_json_and_xlsx_literal_values',
    'tests.test_output_safety.OutputSafetyTests.test_template_downloads_encode_filename_and_keep_formulas_only_in_template',
    'tests.test_output_safety.OutputSafetyTests.test_failed_export_does_not_truncate_or_leave_a_partial_file',
    'tests.test_revision_exports.RevisionExportTests.test_revised_wrapped_values_are_exported_without_evidence_or_history',
    'tests.test_result_quality.ResultQualityTests.test_audit_export_combines_both_views_once_and_escapes_negative_cells',
    'tests.test_result_quality.ResultQualityTests.test_audit_snapshot_replay_and_current_exports',
    'tests.test_result_quality.ResultQualityTests.test_audit_snapshot_rejects_untrusted_and_tampered_definitions',
    'tests.test_result_quality.ResultQualityTests.test_financial_snapshot_engine_diff_and_legacy_replay',
    'tests.test_result_quality.ResultQualityTests.test_exact_refund_pages_exports_and_historical_precision',
    'tests.test_result_quality.ResultQualityTests.test_refund_editor_reserves_other_credits_and_checks_exact_draft_before_revision',
    'tests.test_result_quality.ResultQualityTests.test_refund_filters_and_suggestions_reserve_balances_across_the_full_ledger',
    'tests.test_result_revisions.ResultRevisionTests.test_concurrent_refund_merge_rechecks_balances_before_any_write',
    'tests.test_result_revisions.ResultRevisionTests.test_paged_remote_split_blocks_receipt_reduction_and_snapshot_key_bypass',
    'tests.test_quality_rules.QualityRuleTests.test_finance_engine_golden_fingerprint',
    'tests.test_storage_cleanup.StorageCleanupTests.test_kill_before_first_checkpoint_is_reconciled_once_at_startup',
    'tests.test_storage_cleanup.StorageCleanupTests.test_kill_mid_segment_reconciles_disk_then_retry_protects_new_references',
    'tests.test_storage_cleanup.StorageCleanupTests.test_concurrent_child_cleanups_have_one_owner',
    'tests.test_storage_cleanup.StorageCleanupTests.test_two_kills_reconcile_cumulative_deletions_once',
    'tests.test_storage_cleanup.StorageCleanupTests.test_recovery_write_failure_rolls_back_and_releases_gate',
    'tests.test_storage_cleanup.StorageCleanupTests.test_compound_crashes_locked_file_and_disk_full_retry',
    'tests.test_storage_cleanup.StorageCleanupTests.test_transient_inventory_failures_preserve_pending_proof',
    'tests.test_core_regression.ParserRegressionTests.test_multisheet_source_labels_preserve_user_headers',
    'tests.test_core_regression.ParserRegressionTests.test_pdf_page_labels_preserve_extracted_fields',
    'tests.test_core_regression.RouterCompatibilityTests.test_public_routes_remain_available',
)


_STAGES = {
    'product': 'Source allowlist, file content or safety check failed.',
    'readme': 'README copies missing or not byte-identical.',
    'dependencies': 'Windows dependency lock missing or incompatible.',
    'runtime': 'Embedded runtime checksum manifest missing or invalid.',
    'tests': 'Offline test inputs missing or unsafe.',
    'suite': 'Offline tests could not be completed.',
}


def _elapsed(start):
    return (time.perf_counter_ns() - start) // 1000 / 1000


def _report_path(target):
    path = Path(target).absolute()
    need(not str(path).startswith(('\\\\', '//')) and path.suffix.lower() == '.json'
         and not {s.lower() for s in path.parts} & {'.git', '.codex', '.agents', '.aws', '..'}
         and not path.name.lower().endswith('.local.json') and not path.name.lower().startswith('.env'),
         '请指定本机 JSON 报告文件')
    safe_name(path.name)
    need(path.parent.resolve(strict=True) == path.parent and path.parent.is_dir(), '报告目录必须存在且不是链接')
    return path


def _report_target(target):
    path = _report_path(target)
    need(not os.path.lexists(path), '请使用未占用的新文件名')
    return path


def _write_report(path, report):
    # Stage on the same volume and publish without overwriting a racing writer.
    with tempfile.TemporaryDirectory(prefix='.a23-report-', dir=path.parent) as folder:
        staged = Path(folder) / 'report.json'
        with staged.open('x', encoding='utf-8', newline='\n') as output:
            json.dump(report, output, indent=2, allow_nan=False)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        if os.name == 'nt':
            staged.rename(path)
        else:
            os.link(staged, path)


def _timed_suite():
    """Report-mode child. Emit only a case index, a fixed outcome and elapsed time."""
    import unittest

    class TimedResult(unittest.TextTestResult):
        def startTest(self, test):
            super().startTest(test)
            self.started = time.perf_counter_ns()
            self.outcome = 'failed'

        def addSuccess(self, test):
            super().addSuccess(test)
            self.outcome = 'passed'

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self.outcome = 'skipped'

        def stopTest(self, test):
            super().stopTest(test)
            if test.id() in OFFLINE_CASES:
                print('A23_CASE', OFFLINE_CASES.index(test.id()), self.outcome,
                      time.perf_counter_ns() - self.started, flush=True)

    class Runner(unittest.TextTestRunner):
        resultclass = TimedResult

    unittest.main(module=None, testRunner=Runner)


def _case_results(output, checks):
    # Never take test names, exception strings or paths from the child.
    for index, status, ns in re.findall(r'^A23_CASE ([0-9]{1,3}) (passed|failed|skipped) ([0-9]{1,12})$', output, re.M):
        index = int(index)
        need(index < len(OFFLINE_CASES), '离线测试编号无效')
        item = checks[OFFLINE_CASES[index]]
        need(item['status'] == 'not_run', '离线测试结果重复')
        reason = {'failed': 'Test failed.', 'skipped': 'Test skipped.'}.get(status)
        item.update(status=status, duration_ms=int(ns) // 1000 / 1000, reason=reason)


def _run_offline_suite(checks, timed):
    # Keep the verifier free of backend imports. Tests initialize isolated
    # storage before importing the app and use TestClient without a listener.
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE',
                                           'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'HOME') if key in os.environ}
    runner = ['-m', 'unittest']
    if timed:
        runner = ['-c', 'import runpy, sys; runpy.run_path(sys.argv.pop(1))["_timed_suite"]()', str(BASE / 'verify.py')]
    with tempfile.TemporaryDirectory(prefix='.a23-check-', dir=SOURCE.parent) as folder:
        env.update(TEMP=folder, TMP=folder, TMPDIR=folder, PYTHON_DOTENV_DISABLED='1', PYTHONUTF8='1')
        try:
            result = subprocess.run([sys.executable, '-B', '-W', 'default', *runner, '-v', *OFFLINE_CASES],
                                    cwd=SOURCE, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                    encoding='utf-8', errors='replace', timeout=120)
        except subprocess.TimeoutExpired as exc:
            if timed and exc.stdout:
                partial = exc.stdout.decode('utf-8', 'replace') if isinstance(exc.stdout, bytes) else exc.stdout
                _case_results(partial.replace('\r\n', '\n'), checks)
            checks['suite']['reason'] = 'Offline test timeout.'
            raise Invalid('离线自检超时') from None
    if timed:
        _case_results(result.stdout, checks)
    if result.returncode != 0:
        checks['suite']['reason'] = 'Offline test process failed.'
        failures = re.findall(r'^(?:ERROR|FAIL): (test_\w+)', result.stderr, re.M)
        failed = [case.split('.')[-1] for case in OFFLINE_CASES if case.split('.')[-1] in failures]
        raise Invalid('离线自检失败，' + (', '.join(failed) or '请单独运行对应 Python 测试'))
    if re.search(r'Warning:|Exception ignored', result.stderr + result.stdout):
        checks['suite']['reason'] = 'Warning or cleanup error.'
        raise Invalid('离线自检出现警告或清理异常')
    checks['suite']['reason'] = 'Incomplete, skipped or inconsistent test results.'
    if timed:
        need(all(checks[case]['status'] == 'passed' for case in OFFLINE_CASES), '离线自检缺少完整的逐项结果')
    need(re.search(rf'^Ran {len(OFFLINE_CASES)} tests in [^\n]+\n\nOK\s*\Z', result.stderr, re.M),
         '离线自检未完整执行或含跳过项')


# The measured workflow uses these generators and helpers in addition to the
# selected offline checks, tests/__init__.py and the isolated runtime.
_MIXED_MODULES = {'test_batch_soak', 'test_business_scale', 'test_business_benchmark',
                  'test_offline_acceptance', 'test_pdf_golden'}


def _offline_modules():
    return {'__init__', 'isolated_runtime', *(case.split('.')[1] for case in OFFLINE_CASES)}


def _product_label(name):
    return 'demo.' + ('public-settings' if name == '.env.example' else name.replace('/', '.'))


def _report_manifest(inputs, lock, runtime):
    """Fingerprint only inputs already read and validated, never absolute paths or lock text."""
    sources = {_product_label(name): checksum for name, checksum in inputs['files'].items()
               if name != 'requirements.txt'}
    sources.update({name: checksum for name, checksum in inputs.items()
                    if name.endswith(('.md', '.py', '.json', '.go', '.nsi'))})
    dependencies = {
        'target': digest(VERSION.encode()), 'requirements.txt': inputs['files']['requirements.txt'],
        REQUIREMENTS_LOCK.name: inputs[REQUIREMENTS_LOCK.name], 'runtime-win312.sha256': inputs['runtime-win312.sha256'],
        **{name.replace('/', '.'): checksum for name, checksum in runtime.items()},
    }
    for line in lock.splitlines():
        if line and not line.startswith('#'):
            # Binary changes at an unchanged package version also matter. Package
            # names in a locally refreshed lock are not trusted public labels.
            package = canonicalize_name(line.partition('==')[0])
            dependencies['wheel.' + digest(package.encode())] = digest(line.encode())
    return {'sources': sources, 'dependencies': dependencies}


def _baseline_inputs():
    return {'target': VERSION, 'product': PRODUCT_FILES, 'tests': OFFLINE_CASES}


def _fingerprint(inputs):
    return digest(json.dumps(inputs, sort_keys=True, separators=(',', ':')).encode())


def mixed_settings(*, minutes, rounds):
    """One allowlisted schedule, shared by the verifier and the actual mixed run."""
    need(type(minutes) is int and type(rounds) is int and 0 <= minutes <= 60
         and 3 <= rounds <= 100 and (not minutes or rounds == 3), '混合负载计划无效')
    workload = dict(mode='mixed', minutes=minutes, rounds=rounds, warmup=1,
                    books=10, sheets_per_book=4, rows_per_sheet=2048, window_rows=16, workers=8,
                    cache_sheets=32, parse_slots=2, quality_cache_mib=1, history_limit=100,
                    reclaim_bytes=128 * 1024)
    return dict(workload=workload, workload_sha256=_fingerprint(workload))


def _collect_inputs(inputs, stage=nullcontext):
    """Read exactly the same bytes for a source report and for a measured run."""
    def read(path):
        need(path.resolve() == path and path.is_file(), f'离线校验文件缺失或为链接 {path.name}')
        data = path.read_bytes()
        inputs[path.name] = digest(data)
        return data

    with stage('product'):
        read(BASE / 'verify.py')
        files = read_product()
        inputs['files'] = {name: digest(data) for name, data in files.items()}
    with stage('readme'):
        need(read(SOURCE.parent / 'README.md') == files['README.md'], '根目录和 demo 的 README.md 字节不一致')
    with stage('dependencies'):
        lock = read(REQUIREMENTS_LOCK).decode('utf-8')
        pins = check_requirements_lock(files['requirements.txt'], lock)
    with stage('runtime'):
        runtime = original_runtime(read(BASE / 'runtime-win312.sha256').decode('ascii'))
    with stage('tests'):
        # Never fall through to an unrelated installed 'tests' package.
        for name in sorted(_offline_modules() | _MIXED_MODULES):
            read(SOURCE / 'tests' / f'{name}.py')
        read(SOURCE / 'tests' / 'finance_cases.json')
        read(BASE / 'installer' / (TITLE + '.nsi'))
        read(BASE / 'launcher' / 'launcher.go')
    return lock, runtime, len(files), len(pins)


def mixed_baseline():
    """No tests, report writes or release artifacts in the sampler process."""
    inputs = _baseline_inputs()
    _collect_inputs(inputs)
    return _fingerprint(inputs)


def offline_preflight(report_json=None, *, minutes=15, rounds=3):
    """Validate source inputs and selected in-process ASGI checks, never dist/."""
    started = time.perf_counter_ns()
    checks = {name: dict(status='not_run', duration_ms=None, reason=None) for name in (*_STAGES, *OFFLINE_CASES)}
    report = dict(schema_version=3, status='failed', baseline_complete=False, checks=checks, manifest=None,
                  **mixed_settings(minutes=minutes, rounds=rounds))
    inputs = _baseline_inputs()
    if report_json is not None:
        try:
            report_json = _report_target(report_json)
        except (OSError, RuntimeError, ValueError):
            raise Invalid('请指定现有本机目录内未占用的 JSON 报告路径，不能使用链接') from None

    @contextmanager
    def stage(name):
        item = checks[name]
        start = time.perf_counter_ns()
        item.update(status='failed', reason=_STAGES[name])
        try:
            yield
            item.update(status='passed', reason=None)
        finally:
            item['duration_ms'] = _elapsed(start)

    try:
        lock, runtime, file_count, pin_count = _collect_inputs(inputs, stage)
        if report_json is not None:
            report['manifest'] = _report_manifest(inputs, lock, runtime)
        report['baseline_complete'] = True
        with stage('suite'):
            print(f'源码清单 {file_count} 项，README.md 逐字节一致，Windows 依赖锁 {pin_count} 项，运行时摘要 {len(runtime)} 项。')
            _run_offline_suite(checks, report_json is not None)
        report['status'] = 'passed'
    except Exception:
        if report_json is None:
            raise
        reason = next((item['reason'] for item in checks.values() if item['status'] == 'failed'), 'Preflight failed.')
        raise Invalid('离线检查未通过。' + reason) from None
    finally:
        if report_json is not None:
            report['duration_ms'] = _elapsed(started)
            report['baseline_sha256'] = _fingerprint(inputs)
            try:
                _write_report(report_json, report)
            except OSError:
                raise Invalid('无法保存离线报告，请检查磁盘空间、权限和文件名') from None
    print(f'依赖元数据、权限、导出安全与核心离线自检 {len(OFFLINE_CASES)} 项通过。未构建或检查安装产物。')


_MAX_REPORT = 1024 * 1024
_MAX_BASELINES = 16
_REPORT_ERROR = '报告不可读取或格式无效，请使用本机未链接且不超过 1 MiB 的离线 JSON 报告'


def _unique_object(pairs):
    obj = dict(pairs)
    need(len(obj) == len(pairs), _REPORT_ERROR)
    return obj


def _read_json(target, *, hashes=None):
    """Both types of local evidence use the same path and payload protections."""
    try:
        path = _report_path(target)
        info = path.lstat()
        need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
             and path.resolve(strict=True) == path, _REPORT_ERROR)
        with path.open('rb') as stream:
            need(os.path.samestat(info, os.fstat(stream.fileno())), _REPORT_ERROR)
            raw = stream.read(_MAX_REPORT + 1)
        need(len(raw) <= _MAX_REPORT, _REPORT_ERROR)
        data = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique_object)
        need(isinstance(data, dict), _REPORT_ERROR)
        if hashes is not None:
            # Hash the exact bytes validated through the original descriptor.
            hashes.append(digest(raw))
        return data
    except (TypeError, ValueError, RuntimeError, OSError):
        raise Invalid(_REPORT_ERROR) from None


def _checksum(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value)


def _check_binding(data, error):
    """Neither an opaque digest nor caller-supplied workload fields are sufficient."""
    workload = data['workload']
    need(_checksum(data['baseline_sha256']) and isinstance(workload, dict), error)
    try:
        expected = mixed_settings(minutes=workload.get('minutes'), rounds=workload.get('rounds'))
    except Invalid:
        raise Invalid(error) from None
    # Compare exact scalar types as well. JSON booleans and floats can compare
    # equal to integers in Python even though their canonical encodings differ.
    need(workload == expected['workload']
         and _fingerprint(workload) == data['workload_sha256'] == expected['workload_sha256'], error)


def _same_binding(items):
    need(all(item['schema_version'] == 3 for item in items),
         '旧版证据缺少源码或负载配置绑定，请重新生成第 3 版报告与趋势')
    need(len({item['baseline_sha256'] for item in items}) == 1, '源码输入基线指纹不一致，禁止跨基线核对资源趋势')
    need(len({item['workload_sha256'] for item in items}) == 1, '负载配置指纹不一致，请使用相同的计时或轮数方案')


def _read_report(target, *, hashes=None):
    def duration(value):
        return type(value) in (int, float) and 0 <= value <= 86_400_000

    data = _read_json(target, hashes=hashes)
    try:
        version, complete, checks = data['schema_version'], data['baseline_complete'], data['checks']
        fields = {'schema_version', 'baseline_complete', 'baseline_sha256', 'status', 'duration_ms', 'checks'}
        need(type(version) is int and version in (1, 2, 3), _REPORT_ERROR)
        if version >= 2:
            fields.add('manifest')
        if version == 3:
            fields.update(('workload', 'workload_sha256'))
        need(type(complete) is bool and data.keys() == fields
             and _checksum(data['baseline_sha256']) and duration(data['duration_ms'])
             and data['status'] in ('passed', 'failed') and isinstance(checks, dict)
             and 0 < len(checks) <= 1024, _REPORT_ERROR)
        for key, item in checks.items():
            need(0 < len(key) <= 256 and isinstance(item, dict)
                 and item.keys() == {'status', 'duration_ms', 'reason'}, _REPORT_ERROR)
            status, ms, reason = item['status'], item['duration_ms'], item['reason']
            need(status in ('passed', 'failed', 'not_run', 'skipped')
                 and (ms is None if status == 'not_run' else duration(ms))
                 and (reason is None if status in ('passed', 'not_run')
                      else isinstance(reason, str) and 0 < len(reason) <= 256), _REPORT_ERROR)
        if version == 3:
            _check_binding(data, _REPORT_ERROR)
        if version >= 2 and complete:
            manifest = data['manifest']
            need(isinstance(manifest, dict) and manifest.keys() == {'sources', 'dependencies'}, _REPORT_ERROR)
            for group in manifest.values():
                need(isinstance(group, dict) and 0 < len(group) <= 2048 and
                     all(0 < len(key) <= 256 and _checksum(sha) for key, sha in group.items()), _REPORT_ERROR)
        else:
            need(data.get('manifest') is None, _REPORT_ERROR)
        return data
    except (KeyError, TypeError):
        raise Invalid(_REPORT_ERROR) from None


def _public_label(name):
    # Both files may come from another machine. Only names compiled into this
    # verifier can be printed verbatim. Never echo paths, reasons or raw JSON.
    if name in _PUBLIC_LABELS:
        return name
    if re.fullmatch(r'wheel\.[a-f0-9]{64}', name):
        return name[:22]
    return '#' + digest(name.encode('utf-8', 'surrogatepass'))[:16]


_AUXILIARY_NAMES = {
    'README.md', 'verify.py', 'finance_cases.json', 'launcher.go', TITLE + '.nsi',
    *(name + '.py' for name in _offline_modules()),
}
_MIXED_NAMES = {name + '.py' for name in _MIXED_MODULES}
_PUBLIC_LABELS = {
    *_STAGES, *OFFLINE_CASES, *_AUXILIARY_NAMES, *_MIXED_NAMES,
    'target', 'requirements.txt', REQUIREMENTS_LOCK.name, 'runtime-win312.sha256',
    *(_product_label(name) for name in PRODUCT_FILES),
    *('runtime.' + name for name in ORIGINAL_RUNTIME),
}


def _baseline_paths(paths):
    need(2 <= len(paths) <= _MAX_BASELINES + 1, '请指定 1–16 份基准报告和 1 份当前报告')
    need(len({Path(path).absolute() for path in paths}) == len(paths),
         '基准与当前报告路径不能重复')
    return paths[:-1]


def compare_reports(*paths, bindings=None):
    """Compare one current run to per-check medians for a single known-good input set."""
    old = None
    totals, by_case = [], {}
    for path in _baseline_paths(paths):
        sample = _read_report(path)
        checks = sample['checks']
        need(sample['status'] == 'passed' and sample['baseline_complete'] and _STAGES.keys() < checks.keys()
             and all(item['status'] == 'passed' for item in checks.values()), '基准报告必须完整且全部通过')
        if old is None:
            old = sample
            by_case = {key: [] for key in checks}
        else:
            need(sample['baseline_sha256'] == old['baseline_sha256'] and checks.keys() == by_case.keys()
                 and sample.get('manifest') == old.get('manifest'), '多份基准报告的输入指纹、清单及检查项必须一致')
        if bindings is not None:
            bindings.append(sample)
        totals.append(sample['duration_ms'])
        for key, item in checks.items():
            by_case[key].append(item['duration_ms'])

    new = _read_report(paths[-1])
    if bindings is not None:
        bindings.append(new)
    before, after = old['checks'], new['checks']
    blocked = new['status'] != 'passed' or not new['baseline_complete']
    if not new['baseline_complete']:
        print('当前报告基线不完整，无法对比输入指纹与清单。')
    else:
        print('输入指纹一致。' if old['baseline_sha256'] == new['baseline_sha256'] else '输入指纹已变更。')
        if old['schema_version'] == 3 and new['schema_version'] < 3:
            print('当前报告丢失负载配置绑定。')
            blocked = True
        if old['schema_version'] == 1 or new['schema_version'] == 1:
            print('旧版报告没有逐项清单，仅对比总指纹、检查项和耗时。')
            if new['schema_version'] < old['schema_version']:
                print('当前报告丢失逐项清单。')
                blocked = True
        else:
            for section, title in [('sources', '源码'), ('dependencies', '依赖')]:
                left, right = old['manifest'][section], new['manifest'][section]
                changed = {key for key in left.keys() & right.keys() if left[key] != right[key]}
                for action, keys in [('新增', right.keys() - left.keys()), ('移除', left.keys() - right.keys()),
                                     ('变更', changed)]:
                    if keys:
                        print(f'{title}{action} ({len(keys)}) ' + ', '.join(map(_public_label, sorted(keys))))

    def slower(label, samples, last):
        # Microseconds are integral. An even sample count can produce a
        # half-microsecond median, which is exactly representable as well.
        first_us, last_us = median(round(ms * 1000) for ms in samples), round(last * 1000)
        if last_us - first_us >= 500_000 and 2 * last_us >= 3 * first_us:
            print(f'耗时回归 {label} {first_us / 1000:.4f} ms -> {last:.3f} ms')
            return True
        return False

    if len(totals) > 1:
        print(f'耗时按 {len(totals)} 份基准逐项比较，基准总耗时中位数 {median(totals):.4f} ms，'
              f'当前 {new["duration_ms"]:.3f} ms。')
    for key in sorted(before.keys() | after.keys()):
        label = _public_label(key)
        if key not in after:
            print(f'检查缺失 {label}')
            blocked = True
            continue
        status = after[key]['status']
        if key not in before:
            print(f'检查新增 {label} {status}')
        if status != 'passed':
            print(f'检查退化 {label} {status}')
            blocked = True
        elif key in before and slower(label, by_case[key], after[key]['duration_ms']):
            blocked = True
    if slower('总计', totals, new['duration_ms']):
        blocked = True
    need(not blocked, '报告对比未通过，请检查当前验收结果和退化项。')
    print('报告对比通过，未发现检查缺失、失败或显著耗时回归。')


_MIB = 1024 * 1024
_TREND_ERROR = '混合负载趋势摘要格式无效，请使用 --mixed 生成的脱敏 JSON'


_SEGMENTS = {'early': '前段', 'middle': '中段', 'late': '后段'}


def _counter(value, minimum=0):
    return type(value) is int and minimum <= value <= 2**53 - 1


def _valid_slope(value, samples):
    if samples < 2:
        return value is None
    return type(value) in (float, int) and abs(value) <= 2**53 - 1 and round(value, 6) == value


def _check_segments(data):
    parts = data['rss_segments']
    elapsed = data['elapsed_seconds']
    need(isinstance(parts, dict) and parts.keys() == _SEGMENTS.keys(), _TREND_ERROR)
    for part in parts.values():
        need(isinstance(part, dict) and part.keys() == {
            'samples', 'span_seconds', 'slope_mib_per_min', 'range_bytes'}, _TREND_ERROR)
        n, span = part['samples'], part['span_seconds']
        spread, slope = part['range_bytes'], part['slope_mib_per_min']
        need(_counter(n) and _valid_slope(slope, n)
             and type(span) in (int, float) and 0 <= span <= elapsed / 3 + 0.001
             and round(span, 3) == span and (span > 0 if n >= 2 else span == 0)
             and (spread is None if not n else _counter(spread)), _TREND_ERROR)
        if n:
            need((n > 1 or spread == 0) and (spread or not slope)
                 and (data['rss_bytes'] is None or spread <= data['rss_bytes']['peak']), _TREND_ERROR)
    total = sum(part['samples'] for part in parts.values())
    late = parts['late']
    # The second half contains the last third and a subset of the middle third.
    # A partial native probe can leave individual samples even if totals are null.
    need(total <= data['measured_rounds'] and (data['rss_bytes'] is None or total == data['measured_rounds'])
         and late['samples'] <= data['tail_rss_samples'] <= late['samples'] + parts['middle']['samples'],
         _TREND_ERROR)
    plateau = None
    if late['samples'] >= 12 and late['span_seconds'] >= 180 and late['span_seconds'] >= 0.8 * elapsed / 3:
        plateau = abs(late['slope_mib_per_min']) <= 0.25 and late['range_bytes'] <= 4 * _MIB
    need(data['rss_plateau'] is plateau, _TREND_ERROR)


def _read_trend(path, *, hashes=None):
    """Accept precisely the numeric summary written by test_batch_soak.mixed_summary."""
    data = _read_json(path, hashes=hashes)
    fields = {'schema_version', 'measured_rounds', 'elapsed_seconds', 'poll_samples',
              'peak_cached_sheets', 'rss_bytes', 'win32_handles', 'tail_rss_samples',
              'tail_rss_slope_mib_per_min', 'max_temporary_entries', 'sqlite_bytes'}
    version = data.get('schema_version')
    need(type(version) is int and version in (1, 2, 3), _TREND_ERROR)
    if version >= 2:
        fields.update(('rss_segments', 'rss_plateau'))
    if version == 3:
        fields.update(('baseline_sha256', 'workload', 'workload_sha256'))
    need(data.keys() == fields, _TREND_ERROR)
    elapsed, rounds = data['elapsed_seconds'], data['measured_rounds']
    tail, slope = data['tail_rss_samples'], data['tail_rss_slope_mib_per_min']
    need(_counter(rounds, 3) and type(elapsed) in (float, int) and 0 < elapsed <= 86_400
         and _counter(data['poll_samples'], rounds + 1) and _counter(data['peak_cached_sheets'])
         and _counter(data['max_temporary_entries']) and _counter(tail) and tail <= rounds
         and _valid_slope(slope, tail), _TREND_ERROR)
    for key in ('rss_bytes', 'win32_handles'):
        counter = data[key]
        if counter is None:
            continue  # No native probe on this host. Never substitute a zero.
        need(isinstance(counter, dict)
             and counter.keys() == {'baseline', 'peak', 'final', 'change_from_baseline', 'drop_from_peak'}
             and all(_counter(counter[k]) for k in ('baseline', 'peak', 'final', 'drop_from_peak'))
             and type(counter['change_from_baseline']) is int
             and counter['peak'] >= counter['baseline']
             and counter['peak'] - counter['final'] == counter['drop_from_peak']
             and counter['final'] - counter['baseline'] == counter['change_from_baseline'], _TREND_ERROR)
    db = data['sqlite_bytes']
    need(isinstance(db, dict) and db.keys() == {'baseline_after', 'final_before', 'final_after',
                                                'final_reclaimed', 'final_wal', 'final_shm', 'max_wal_after'}
         and all(_counter(v) for v in db.values()) and db['final_wal'] <= db['max_wal_after']
         and db['final_before'] - db['final_after'] == db['final_reclaimed'], _TREND_ERROR)
    if version >= 2:
        _check_segments(data)
    if version == 3:
        _check_binding(data, _TREND_ERROR)
        minutes = data['workload']['minutes']
        # Timed runs stop at the first complete round after the requested
        # duration, with a three-round minimum. Fixed runs never overrun.
        need(elapsed >= minutes * 60 if minutes else rounds == data['workload']['rounds'], _TREND_ERROR)
    return data


def _trend_limits(data):
    # These absolute limits mirror the sampler. A larger retained database or
    # a different slope on a shorter run is not on its own evidence of a leak.
    failures = []
    if data['max_temporary_entries'] or data['sqlite_bytes']['max_wal_after']:
        failures.append('临时目录或 WAL 残留')
    if data['peak_cached_sheets'] > 32:
        failures.append('工作表缓存超限')
    rss, handles = data['rss_bytes'], data['win32_handles']
    if rss and (rss['change_from_baseline'] > 32 * _MIB or rss['peak'] - rss['baseline'] >= 96 * _MIB):
        failures.append('RSS 增长超限')
    if handles and (handles['change_from_baseline'] > 16 or handles['peak'] - handles['baseline'] > 80):
        failures.append('句柄增长超限')
    return failures


def compare_trends(*paths, bindings=()):
    samples = [_read_trend(path) for path in _baseline_paths(paths)]
    need(not any(map(_trend_limits, samples)), '资源基准报告含残留或已超出混合负载限额')
    current = _read_trend(paths[-1])
    _same_binding([*bindings, *samples, current])
    for report in bindings:
        _verify_manifest(report)
    print(f'资源趋势（{len(samples)} 份基准的逐项中位数 -> 本次，括号内为差值）')

    def show(label, key, group=None, scale=1):
        def read(row):
            if group in _SEGMENTS:
                return row['rss_segments'][group][key]
            if key == 'growth':
                db = row['sqlite_bytes']
                return (db['final_after'] - db['baseline_after']) / row['measured_rounds']
            section = row[group] if group else row
            return section[key] if section is not None else None

        previous = [read(row) for row in samples]
        value = read(current)
        digits = 6 if key.endswith('slope_mib_per_min') else 3 if scale != 1 or key.endswith('_seconds') else 1
        if None in previous or value is None:
            observation = '缺失' if value is None else f'可用 {value / scale:.{digits}f}'
            print(f'{label} 不可比，基准有效 {len(previous) - previous.count(None)} 份，本次{observation}')
            return
        first, last = median(previous) / scale, value / scale
        if digits == 1 and first.is_integer() and last.is_integer():
            digits = 0
        print(f'{label} {first:.{digits}f} -> {last:.{digits}f} ({last - first:+.{digits}f})')

    run = {'measured_rounds': '计量轮数', 'elapsed_seconds': '耗时（秒）', 'poll_samples': '轮询次数',
           'tail_rss_samples': '后半程 RSS 样本数'}
    for key, title in run.items():
        show(title, key)
    if any(row[key] != current[key] for row in samples for key in run):
        print('时长、轮数或采样次数不同，资源差值仅供参考。')
    show('后半程 RSS 斜率（MiB 每分钟）', 'tail_rss_slope_mib_per_min')
    for group, title in _SEGMENTS.items():
        show(title + ' RSS 样本数', 'samples', group)
        show(title + ' 采样跨度（秒）', 'span_seconds', group)
        show(title + ' RSS 斜率（MiB 每分钟）', 'slope_mib_per_min', group)
        show(title + ' RSS 极差（MiB）', 'range_bytes', group, _MIB)
    flags = [row['rss_plateau'] for row in samples]
    labels = {True: '达到', False: '未达到', None: '不可判定'}
    print(f'后段 RSS 平台期仅供观察，基准达到 {flags.count(True)} 份，未达到 {flags.count(False)} 份，'
          f'不可判定 {flags.count(None)} 份，本次{labels[current["rss_plateau"]]}。')
    for group, label, scale in [('rss_bytes', 'RSS（MiB）', _MIB), ('win32_handles', 'Win32 句柄', 1)]:
        for key, title in [('baseline', '预热'), ('peak', '峰值'), ('final', '末值'),
                           ('drop_from_peak', '峰值回落'), ('change_from_baseline', '净增')]:
            show(label + title, key, group, scale)
    for key, title in [('baseline_after', '预热后'), ('final_before', '末轮压缩前'), ('final_after', '末轮压缩后'),
                       ('final_reclaimed', '末轮回收'), ('final_wal', '末轮 WAL'), ('final_shm', '末轮 SHM'),
                       ('max_wal_after', '维护后最大 WAL')]:
        show('SQLite ' + title + '（字节）', key, 'sqlite_bytes')
    show('SQLite 压缩后每轮平均净增（字节）', 'growth')
    show('工作表缓存峰值', 'peak_cached_sheets')
    show('临时目录最多残留项', 'max_temporary_entries')
    failures = _trend_limits(current)
    need(not failures, '资源趋势检查未通过，' + '、'.join(failures))
    print('资源趋势摘要核对完成，可用计数未超出混合负载限额。')


def _verify_manifest(report):
    """Check names and reconstruct the input fingerprint without trusting unlisted labels.

    Historical product hashes come from the evidence. Read the paired dependency
    pins to check the separate wheel and runtime entries, which are not part of
    the original aggregate checksum. No directory scan or child tests.
    """
    error = '归档报告清单、依赖锁或输入指纹不一致，请使用对应版本的检查工具和依赖清单'
    try:
        need(report['baseline_complete'], error)
        src = report['manifest']['sources']
        inputs = _baseline_inputs()
        names = _AUXILIARY_NAMES | _MIXED_NAMES if report['schema_version'] == 3 else _AUXILIARY_NAMES
        inputs.update({name: src[name] for name in names})
        files = inputs['files'] = {name: src[_product_label(name)] for name in PRODUCT_FILES
                                   if name != 'requirements.txt'}
        need(inputs['README.md'] == files['README.md'], error)

        def local(path):
            need(path.resolve(strict=True) == path and path.is_file(), error)
            return path.read_bytes()

        requirements = local(SOURCE / 'requirements.txt')
        lock = local(REQUIREMENTS_LOCK)
        runtime = local(BASE / 'runtime-win312.sha256')
        files['requirements.txt'] = digest(requirements)
        inputs[REQUIREMENTS_LOCK.name] = digest(lock)
        inputs['runtime-win312.sha256'] = digest(runtime)
        check_requirements_lock(requirements, lock.decode('utf-8'))
        pins = original_runtime(runtime.decode('ascii'))
        need(report['manifest'] == _report_manifest(inputs, lock.decode('utf-8'), pins)
             and report['baseline_sha256'] == _fingerprint(inputs), error)
    except (KeyError, OSError, RuntimeError, ValueError):
        raise Invalid(error) from None


def verify_evidence(report_path, trend_path=None):
    """Read-only archive check. A file hash needs an independent trusted record."""
    hashes = []
    report = _read_report(report_path, hashes=hashes)
    need(report['schema_version'] in (2, 3) and report['baseline_complete'] and report['status'] == 'passed'
         and report['checks'].keys() == set(_STAGES) | set(OFFLINE_CASES)
         and all(item['status'] == 'passed' for item in report['checks'].values()),
         '归档需要第 2 或 3 版完整通过的脱敏报告和全部指定检查项')
    _verify_manifest(report)
    if trend_path is not None:
        trend = _read_trend(trend_path, hashes=hashes)
        _same_binding([report, trend])
        failures = _trend_limits(trend)
        need(not failures, '归档趋势检查未通过，' + '、'.join(failures))
    print('归档验收报告 SHA256 ' + hashes[0])
    if trend_path is not None:
        print('归档资源趋势 SHA256 ' + hashes[1])
    print('归档结构检查通过，请与独立保存的可信摘要核对。')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dist', type=Path)
    mode.add_argument('--offline', action='store_true', help='仅检查源码、依赖元数据和离线回归，不读取或构建发行包')
    mode.add_argument('--verify-evidence', nargs='+', action='append', type=Path, metavar='JSON',
                      help='只读核验完整离线报告，可附同基线同负载的第 3 版资源趋势，显示原始文件 SHA256')
    mode.add_argument('--compare-reports', nargs='+', action='append', type=Path, metavar='JSON',
                      help='1–16 份基准及最后 1 份当前报告，缺项、失败或较中位数增长至少 50%% 且增加至少 500 ms 时阻断')
    parser.add_argument('--compare-trends', nargs='+', action='append', type=Path, metavar='JSON',
                        help='同基线同负载的第 3 版趋势，1–16 份基准及最后 1 份当前摘要，可追加到 --compare-reports')
    parser.add_argument('--report-json', action='append', type=Path, metavar='PATH', help='将离线检查结果写入新建的脱敏 JSON 文件')
    plan = parser.add_mutually_exclusive_group()
    plan.add_argument('--mixed-minutes', action='append', metavar='N',
                      help='仅声明验收报告对应的混合压测时长，1–60 分钟，默认 15 分钟')
    plan.add_argument('--mixed-rounds', action='append', metavar='N',
                      help='改用固定轮数声明验收报告对应的混合压测，3–100 轮')
    args = parser.parse_args(argv)
    if args.report_json is not None and (not args.offline or len(args.report_json) != 1):
        parser.error('--report-json 仅可与 --offline 一起使用一次')
    minutes, rounds = 15, 3
    values = args.mixed_minutes or args.mixed_rounds
    if values:
        if not args.report_json or len(values) != 1 or not re.fullmatch('[1-9][0-9]{0,2}', values[0]):
            parser.error('混合压测方案仅可与 --offline --report-json 一起指定一次，请填写正整数')
        if args.mixed_minutes:
            minutes = int(values[0])
        else:
            minutes, rounds = 0, int(values[0])
        if minutes > 60 or not 3 <= rounds <= 100:
            parser.error('混合压测时长为 1–60 分钟，固定轮数为 3–100')
    if args.compare_trends and (args.offline or args.dist is not None or args.verify_evidence):
        parser.error('--compare-trends 不能用于 --offline、--verify-evidence 或 --dist')
    if args.verify_evidence:
        if len(args.verify_evidence) != 1 or len(args.verify_evidence[0]) not in (1, 2):
            parser.error('--verify-evidence 需要一份验收报告和可选的一份资源趋势')
        return verify_evidence(*args.verify_evidence[0])
    comparisons = [(fn, group) for fn, group in ((compare_reports, args.compare_reports),
                                                  (compare_trends, args.compare_trends)) if group]
    if comparisons:
        if any(len(group) != 1 or not 2 <= len(group[0]) <= _MAX_BASELINES + 1 for _, group in comparisons):
            parser.error('每种对比只可指定一次，须提供 1–16 份基准和 1 份当前报告')
        # A timing regression must not suppress evidence from the soak, or vice versa.
        errors = []
        # Keep the parsed reports, never reopen their paths to associate
        # them with trends. Even independent lists must share one binding.
        bindings = []
        for compare, group in comparisons:
            try:
                if len(comparisons) == 1:
                    compare(*group[0])
                    continue
                if compare is compare_trends:
                    need(len(bindings) == len(args.compare_reports[0]), '报告不完整，无法核对资源趋势绑定')
                compare(*group[0], bindings=bindings)
            except Invalid as error:
                errors.append(str(error))
        need(not errors, '\n'.join(errors))
    elif args.offline:
        offline_preflight(args.report_json[0] if args.report_json else None, minutes=minutes, rounds=rounds)
    else:
        dist = args.dist or BASE/'dist'
        audit(dist/TITLE, dist/ZIP_NAME, require_frozen=dist.resolve() == BASE/'dist')


if __name__ == '__main__':
    try:
        main()
    except (Invalid, OSError, UnicodeError) as err:
        sys.exit(str(err))
