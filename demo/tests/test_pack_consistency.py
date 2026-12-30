"""Source-only Windows release checks. Never import the builder or open dist/."""
import ast
import base64
from collections import Counter
from copy import deepcopy
from email.message import Message
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipInfo


PACK = Path(__file__).resolve().parents[2] / 'windows-pack'
spec = importlib.util.spec_from_file_location('windows_pack_verify', PACK / 'verify.py')
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


class WindowsPackConsistencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = verify.read_product()
        cls.lock = verify.REQUIREMENTS_LOCK.read_text(encoding='utf-8')

    def test_product_contains_all_modules_and_only_public_learning_data(self):
        modules = {p.relative_to(verify.SOURCE).as_posix()
                   for p in (verify.SOURCE / 'backend').rglob('*.py')}
        self.assertEqual({name for name in self.files if name.startswith('backend/')}, modules)
        self.assertEqual({name for name in self.files if name.startswith('learning_data/')},
                         {'learning_data/README.txt'})
        self.assertEqual(len(self.files), len(verify.PRODUCT_FILES))
        self.assertEqual(len(set(verify.LIBRARY_TOOLS)), len(verify.LIBRARY_TOOLS))
        self.assertIn('backend/duplicate_retention.py', self.files)
        self.assertIn('backend/finance.py', self.files)
        for module in ('quality_rules', 'result_quality', 'batch_duplicates', 'duplicate_review',
                       'embedded/excel_backend', 'excel_segments', 'storage_errors', 'sqlite_recovery',
                       'data_snapshot', 'snapshot_archive'):
            self.assertIn(f'backend/{module}.py', self.files)
        self.assertIn('backend/pdf_tables.py', self.files)
        self.assertIn('backend/pdf_margins.py', self.files)
        self.assertIn('backend/pdf_layout.py', self.files)
        self.assertNotIn('CHANGELOG.md', self.files)
        self.assertEqual({p for p in self.files if '/' not in p}, set(verify.ROOT_FILES))

    def test_local_scripts_stay_out_of_the_application_manifest(self):
        # Source tests track the entire tree. The verifier itself also runs on
        # a checkout containing only the product files and Windows build inputs.
        scripts = {path.relative_to(verify.SOURCE).as_posix()
                   for folder in ('tests', 'tools') for path in (verify.SOURCE / folder).rglob('*')
                   if path.suffix.casefold() in {'.py', '.js', '.cjs', '.mjs', '.json'} and path.is_file()}
        self.assertTrue({'tests/browser_smoke.py', 'tests/local_http_smoke.cjs', 'tests/test_pack_consistency.py',
                         'tests/browser_finance.js', 'tests/browser_finance_pages.js',
                         'tests/browser_finance_audit.js', 'tests/browser_finance_reversal.js',
                         'tests/browser_finance_targeted.js', 'tests/browser_finance_editor.js',
                         'tests/test_business_scale.py', 'tests/finance_cases.json',
                         'tests/test_data_snapshot.py', 'tests/test_snapshot_archive.py',
                         'tests/test_duplicate_upgrade.py', 'tests/test_schema_upgrade.py',
                         'tests/test_database_recovery.py',
                         'tests/isolated_runtime.py', 'tools/benchmark_core.py'} <= scripts)
        for script in sorted(scripts | {'tests/finance_cases.json.bak', 'tests/finance_cases_v1.json',
                                        'tests/trace-10k.json', 'tests/trace-50k.json', 'tests/trace-lru.json',
                                        'tests/trace-complex.json', 'tests/trace-history.json', 'tests/trace-disk.json'}):
            leaf = Path(script).name
            with self.subTest(script=script):
                archive = self.archive_metadata(script)
                with self.assertRaisesRegex(verify.Invalid, '违禁目录'):
                    verify.inspect(verify.archive_entries(archive), self.files)
                archive.read.assert_not_called()
                if leaf == '__init__.py':  # shared with real product packages
                    continue
                for path in (leaf, 'backend/' + leaf.upper()):
                    with patch.object(verify, 'PRODUCT_FILES', (*verify.PRODUCT_FILES, path)):
                        with self.assertRaisesRegex(verify.Invalid, '本地测试脚本'):
                            verify.read_product()
                # A wheel may legitimately contain a module with the same basename.
                verify.check_path(verify.SITE + 'example/' + leaf)

    def test_installment_reports_and_restore_locks_are_private(self):
        for name in ('Installment_Audit.json', 'installment-audit-v1-draft.csv',
                     'logs/INSTALLMENT-AUDIT-V0 (2).JSON', '.a23-restore.lock'):
            archive = self.archive_metadata(name)
            with self.subTest(name=name), self.assertRaisesRegex(verify.Invalid, '违禁文件'):
                verify.inspect(verify.archive_entries(archive), self.files)
            archive.read.assert_not_called()

    def test_offline_snapshots_and_restore_staging_are_private(self):
        for folder in ('.a23-snapshots', '.a23-snapshot-abc', '.a23-restore-temp'):
            archive = self.archive_metadata(folder.upper() + '/manifest.json')
            with self.subTest(folder=folder), self.assertRaisesRegex(verify.Invalid, '违禁目录'):
                verify.inspect(verify.archive_entries(archive), self.files)
            archive.read.assert_not_called()

    def test_read_product_needs_no_tests_or_tools_directories(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(verify, 'SOURCE', Path(tmp)):
            for name, data in self.files.items():
                path = verify.SOURCE / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            self.assertEqual(verify.read_product(), self.files)
            extra = 'backend/missing_from_manifest.py'
            (verify.SOURCE / extra).write_bytes(b'')
            with self.assertRaisesRegex(verify.Invalid, re.escape(extra)):
                verify.read_product()

    def test_manifest_rejects_omissions_and_duplicate_paths(self):
        files = verify.PRODUCT_FILES
        for omitted in files:
            bad = tuple(name for name in files if name != omitted)
            with self.subTest(omitted=omitted), patch.object(verify, 'PRODUCT_FILES', bad):
                with self.assertRaisesRegex(verify.Invalid, re.escape(omitted)):
                    verify.read_product()
        for duplicate in ('main.py', 'MAIN.py', 'backend/DUPLICATE_RETENTION.py'):
            with self.subTest(path=duplicate), patch.object(verify, 'PRODUCT_FILES', files + (duplicate,)):
                with self.assertRaises(verify.Invalid):
                    verify.read_product()
        with self.assertRaisesRegex(verify.Invalid, 'README'):
            verify.product_checks({**self.files, 'README.md': b''})

    def test_public_configuration_is_blank_unique_and_complete(self):
        raw = self.files['.env.example'].replace(b'\r\n', b'\n')
        lines = raw.splitlines()
        self.assertEqual(len(lines), len(verify.PUBLIC_SETTINGS))
        self.assertIn(b'A23_DUPLICATE_RETENTION_DAYS=', lines)
        for data in (raw, raw.replace(b'\n', b'\r\n'), b'\n'.join(reversed(lines))):
            verify.product_checks({**self.files, '.env.example': data})
        for bad in (lines[:-1], lines + lines[:1], lines[:-1] + lines[:1], lines + [b'UNLISTED='],
                    lines + [b''], lines + [b'# comment'], lines[:-1] + [b'OPENAI_API_KEY=example'],
                    lines[:-1] + [b'openai_api_key=']):
            with self.subTest(entries=len(bad)), self.assertRaisesRegex(verify.Invalid, '.env.example'):
                verify.product_checks({**self.files, '.env.example': b'\n'.join(bad) + b'\n'})

    def test_public_settings_match_application_literals_and_provider_keys(self):
        # Scan literals rather than comments. Limit the exception for legacy
        # model selectors and dynamic provider prefixes to the gateway itself.
        compatibility = {'A23_ACTIVE_PROVIDER', 'A23_ACTIVE_PROVIDER_TYPE', 'A23_LLM_PROVIDER',
                         'A23_LLM_PROVIDER_TYPE', 'A23_LOCAL_PROVIDER', 'A23_LLM', 'A23_DEEPSEEK',
                         'A23_KIMI', 'A23_LOCAL', 'A23_OPENAI'}
        active = set()
        for name, source in self.files.items():
            if not name.endswith('.py'):
                continue
            tree = ast.parse(source, filename=name)
            literals = {node.value for node in ast.walk(tree)
                        if isinstance(node, ast.Constant) and isinstance(node.value, str)}
            if name == 'backend/llm_gateway.py':
                literals -= compatibility
                # The gateway constructs these names from its provider prefixes.
                for prefix in ('DEEPSEEK', 'KIMI', 'OPENAI'):
                    self.assertIn(prefix, literals)
                    active.add(prefix + '_API_KEY')
            active.update(key for key in literals if key == 'HISTORY_FILE_DIR' or re.fullmatch(r'A23_[A-Z0-9_]+', key))
        self.assertEqual(active, verify.PUBLIC_SETTINGS)

    def test_pinned_text_accepts_git_line_endings_only(self):
        for name in ('.gitignore', 'requirements.txt'):
            lf = self.files[name].replace(b'\r\n', b'\n')
            crlf = lf.replace(b'\n', b'\r\n')
            # The generic file hash must remain byte-exact for archives and binaries.
            self.assertNotEqual(verify.digest(lf), verify.digest(crlf))
            for data in (lf, crlf):
                with self.subTest(name=name):
                    self.check_text(name, data)
            for data in (lf + b' ', lf + b'\r', lf.replace(b'\n', b'\r'), lf + b'\n'):
                with self.subTest(name=name), self.assertRaises(verify.Invalid):
                    self.check_text(name, data)

    def check_text(self, name, data):
        if name == '.gitignore':
            verify.product_checks({**self.files, name: data})
        else:
            verify.check_requirements_lock(data, self.lock)

    def test_lock_pins_sha256_and_compatible_direct_versions(self):
        fastapi = next(line for line in self.lock.splitlines() if line.startswith('fastapi=='))
        for bad in ('', fastapi[:-1], fastapi.split()[0], fastapi + '\n' + fastapi,
                    'fastapi==0.0.1 ' + fastapi.split()[1], fastapi.replace('sha256:', 'md5:')):
            with self.subTest(line=bad), self.assertRaises(verify.Invalid):
                verify.check_requirements_lock(self.files['requirements.txt'], self.lock.replace(fastapi, bad))

    def test_product_imports_have_windows_distributions(self):
        pins = verify.check_requirements_lock(self.files['requirements.txt'], self.lock)
        local = {Path(name).parts[0].removesuffix('.py') for name in self.files if name.endswith('.py')}
        aliases = {'docx': 'python-docx', 'dotenv': 'python-dotenv', 'multipart': 'python-multipart',
                   'PIL': 'pillow', 'pptx': 'python-pptx', 'pdfminer': 'pdfminer-six'}
        target = tuple(map(int, verify.TARGET_ENV['python_version'].split('.')))
        imported = set()
        for name, source in self.files.items():
            if not name.endswith('.py'):
                continue
            package = '.'.join(Path(name).parts[:-1])
            for node in ast.walk(ast.parse(source, filename=name, feature_version=target)):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    module = importlib.util.resolve_name('.' * node.level + (node.module or ''), package)
                    # backend/__init__.py declares no re-exports. Check the
                    # individual submodules, including lazy and relative imports.
                    if module == 'backend' or not node.module:
                        modules = [module + '.' + alias.name for alias in node.names]
                    else:
                        modules = [module]
                else:
                    continue
                for module in modules:
                    first = module.partition('.')[0]
                    if first in local:
                        path = module.replace('.', '/')
                        self.assertTrue(path + '.py' in self.files or path + '/__init__.py' in self.files,
                                        f'{name}:{node.lineno} imports missing module {module}')
                    else:
                        imported.add(first)
        external = imported - sys.stdlib_module_names
        packages = {verify.canonicalize_name(aliases.get(name, name)) for name in external}
        self.assertEqual(packages - pins.keys(), set())

    def test_windows_metadata_matches_lock_and_target_markers_without_wheels(self):
        requirements = (b'uvicorn[standard]>=0.42,<1; sys_platform == "win32"\n'
                        b'uvloop; sys_platform != "win32"\n')
        metadata, wheels = {}, {}
        lines = [f'# CPython {verify.VERSION} / Windows amd64 / PyPI wheel SHA-256',
                 '# requirements.txt sha256 ' + verify.digest(requirements)]
        for name in sorted(verify.WINDOWS_DEPENDENCIES | {'uvicorn'}):
            msg, wheel = Message(), Message()
            msg['Name'] = name
            msg['Version'] = '0.42.0' if name == 'uvicorn' else '1.0'
            msg['Requires-Python'] = '>=3.12,<3.13'
            wheel['Tag'] = 'cp312-cp312-win_amd64' if name == 'httptools' else 'py3-none-any'
            metadata[name], wheels[name] = msg, wheel
            lines.append(f"{name}=={msg['Version']} --hash=sha256:{verify.digest(name.encode())}")
        for name in verify.WINDOWS_DEPENDENCIES:
            metadata['uvicorn']['Requires-Dist'] = name + '; extra == "standard" and platform_system == "Windows"'
        metadata['uvicorn']['Requires-Dist'] = 'uvloop; sys_platform != "win32"'
        lock = '\n'.join(lines)

        def check(shipped=lock):
            return verify.verify_dependencies(metadata, wheels, requirements, lock=shipped)

        self.assertEqual(check(), len(lines) - 2)
        for name in ('uvicorn', 'watchfiles'):
            original = metadata[name]['Version']
            metadata[name].replace_header('Version', '0.43.0')
            with self.subTest(name=name), self.assertRaisesRegex(verify.Invalid, '依赖锁不符 ' + name):
                check()
            # Without a shipped lock, the refresh path still validates the
            # Windows dependency closure against the direct requirement range.
            self.assertEqual(check(None), len(lines) - 2)
            metadata[name].replace_header('Version', original)
        with self.assertRaisesRegex(verify.Invalid, '锁定清单'):
            check(lock + '\nextra==1.0 --hash=sha256:' + '0' * 64)
        for field, value in (('Name', 'alias'), ('Version', '1.0'), ('Requires-Python', '>=3.10'),
                             ('Requires-Dist', 'uvicorn @ file:///local/uvicorn.whl')):
            extra = Message()
            for key, previous in metadata['httptools'].items():
                extra[key] = previous
            extra[field] = value
            with self.subTest(field=field), patch.dict(metadata, httptools=extra), self.assertRaises(verify.Invalid):
                check()
        wheels['httptools'].replace_header('Tag', 'bad')
        with self.assertRaisesRegex(verify.Invalid, '标签'):
            check()
        wheels['httptools'].replace_header('Tag', 'cp312-cp312-manylinux_2_17_x86_64')
        with self.assertRaisesRegex(verify.Invalid, '标签'):
            check()
        wheels['httptools'].replace_header('Tag', 'cp312-cp312-win_amd64')
        metadata['uvicorn'].replace_header('Requires-Python', '>=3.13')
        with self.assertRaisesRegex(verify.Invalid, '不支持 CPython'):
            check()

    def test_wheel_record_checks_sizes_hashes_and_own_registration(self):
        directory = verify.SITE + 'demo-1.dist-info'
        content = '金额'.encode()
        sha = base64.urlsafe_b64encode(bytes.fromhex(verify.digest(content))).decode().rstrip('=')
        entry = f'demo.py,sha256={sha},{len(content)}\n'
        own = 'demo-1.dist-info/RECORD,,\n'

        def check(record):
            payload = record.encode()
            files = {verify.SITE + 'demo.py': content, directory + '/RECORD': payload}
            verify.check_records({directory: payload}, {path: verify.digest(data) for path, data in files.items()},
                                 sizes={path: len(data) for path, data in files.items()})

        check(entry + own)
        for invalid in ('"unfinished', entry + entry + own, entry, entry + own + own, entry.replace(sha, '') + own,
                        entry.replace(',6', ',2') + own, entry.replace(',6', ',-6') + own):
            with self.subTest(record=invalid), self.assertRaises(verify.Invalid):
                check(invalid)

    def test_original_runtime_pins_and_private_data_exclusions(self):
        pins = verify.original_runtime()
        self.assertIn('runtime/python.exe', pins)
        for path in pins:
            verify.check_path(path)
        for name in ('.env', '.a23_token', 'A23_data.db-workers.lock', 'A23_llm_config.local.json',
                     'learning_data/samples/sample.json', 'tests/test_pack_consistency.py',
                     'tools/benchmark_core.py', 'test_files/.a23-temp/input.txt',
                     verify.SITE + '.a23-temp/input.txt', verify.SITE + 'sample_raw_llm.txt'):
            with self.subTest(path=name), self.assertRaises(verify.Invalid):
                verify.check_path(name)

    def test_windows_paths_preserve_unicode_spaces_and_literal_punctuation(self):
        # Only a text fixture and ZIP metadata. No installer, product tree or ZIP is built.
        name = '数据 示例/报价单 [1] #50% + & (中文).txt'
        content = '表头 → 单价'.encode()
        with tempfile.TemporaryDirectory(prefix='中文路径 [1] # +% ') as folder:
            root = Path(folder) / verify.TITLE
            path = root / name
            path.parent.mkdir(parents=True)
            path.write_bytes(content)
            entries = [(p, read()) for p, directory, read in verify.directory_entries(root) if not directory]
            self.assertEqual(entries, [(name, content)])
        self.assertEqual(verify.safe_name(name), name.split('/'))
        self.assertEqual(verify.check_path(name), name.split('/'))
        archive = self.archive_metadata(name)
        [(relative, directory, read)] = verify.archive_entries(archive)
        self.assertEqual((relative, directory), (name, False))
        archive.read.assert_not_called()
        # A legal name still cannot introduce an unlisted document into the package.
        with self.assertRaisesRegex(verify.Invalid, '额外文件'):
            verify.inspect([(relative, directory, read)], self.files)
        archive.read.assert_not_called()

    def test_directory_rejects_a_junction_before_descending(self):
        root, junction = Mock(), Mock()
        root.name = verify.TITLE
        root.is_dir.return_value = True
        root.lstat.return_value = Mock(st_mode=stat.S_IFDIR, st_file_attributes=0)
        root.iterdir.return_value = [junction]
        junction.lstat.return_value = Mock(st_mode=stat.S_IFDIR,
                                           st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with self.assertRaisesRegex(verify.Invalid, '链接'):
            list(verify.directory_entries(root))
        junction.iterdir.assert_not_called()
        junction.read_bytes.assert_not_called()

    @staticmethod
    def archive_metadata(*paths):
        root = verify.TITLE + '/'
        entries = [ZipInfo(root), *(ZipInfo(root + name) for name in paths)]
        archive = Mock()
        archive.namelist.return_value = [item.filename for item in entries]
        archive.infolist.return_value = entries
        archive.read.side_effect = AssertionError('Unexpected read from an untrusted entry')
        return archive

    def test_rejects_unsafe_and_private_windows_paths_before_reading(self):
        for leaf in ('..', '../其他.txt', '中文\\文件.txt', '费用.xlsx:记录', '发票.pdf.', '文件 ',
                     'AUX .txt', 'COM¹.csv', 'lpt².中文', 'CONIN$', 'conout$.txt', 'NUL.中文',
                     '文?件', '文*件', '文|件', '文"件', '资料\x00.txt', '数据\n.txt',
                     '报告-qa-中文.md', '.a23_token.tmp', '工作区.sqlite3-wal', '.env.本机'):
            name = verify.SITE + '示例/' + leaf
            with self.subTest(leaf=leaf):
                with self.assertRaises(verify.Invalid):
                    verify.check_path(name)
                archive = self.archive_metadata(name)
                with self.assertRaises(verify.Invalid):
                    verify.inspect(verify.archive_entries(archive), self.files)
                archive.read.assert_not_called()

    def test_case_collisions_and_repository_only_documents_are_rejected(self):
        for name in ('CHANGELOG.md', 'changelog.MD', '变更日志.md', 'demo/CHANGELOG.md'):
            with self.subTest(name=name):
                with self.assertRaises(verify.Invalid):
                    verify.product_checks({**self.files, name: b'unlisted'})
                archive = self.archive_metadata(name)
                with self.assertRaisesRegex(verify.Invalid, '额外文件'):
                    verify.inspect(verify.archive_entries(archive), self.files)
                archive.read.assert_not_called()
        name = verify.SITE + '模块/Résumé.txt'
        entries = [(name, False, lambda: b'fixture'), (name.upper(), False, lambda: self.fail('second file read'))]
        with self.assertRaisesRegex(verify.Invalid, '大小写冲突'):
            verify.inspect(entries, self.files)

    def test_file_and_implicit_directory_collisions_in_both_orders(self):
        for first, second in (('pkg', 'PKG/a.py'), ('pkg/a.py', 'pkg'), ('pkg/a.py', 'PKG/b.py')):
            entries = [(verify.SITE + first, False, lambda: b'example'),
                       (verify.SITE + second, False, lambda: self.fail('second entry read'))]
            with self.subTest(first=first, second=second), self.assertRaisesRegex(verify.Invalid, '冲突'):
                verify.inspect(entries, self.files)

    def test_zip_and_nested_stdlib_reject_invalid_entry_attributes_before_read(self):
        for suffix, attribute, value in (
                ('file.py', 'flag_bits', 1), ('file.py', 'external_attr', stat.S_IFLNK << 16),
                ('file.py', 'external_attr', stat.S_IFDIR << 16), ('file.py', 'external_attr', 0x10),
                ('folder/', 'external_attr', stat.FILE_ATTRIBUTE_REPARSE_POINT),
                ('folder/', 'external_attr', stat.S_IFREG << 16), ('folder/', 'file_size', 1)):
            with self.subTest(suffix=suffix, attribute=attribute, value=value):
                archive = self.archive_metadata(verify.SITE + suffix)
                setattr(archive.infolist.return_value[-1], attribute, value)
                with self.assertRaises(verify.Invalid):
                    list(verify.archive_entries(archive))
                archive.read.assert_not_called()
                with patch.object(verify.zipfile, 'ZipFile') as opened:
                    inner = opened.return_value.__enter__.return_value
                    entry = ZipInfo(suffix)
                    setattr(entry, attribute, value)
                    inner.infolist.return_value = [entry]
                    with self.assertRaisesRegex(verify.Invalid, 'ZIP'):
                        verify.check_stdlib(b'')
                    inner.testzip.assert_not_called()

    def test_standard_library_checks_original_names_and_exact_import_paths(self):
        required = ['encodings/__init__.py', 'asyncio/__init__.py', 'sqlite3/__init__.py', 'json/__init__.py']
        with patch.object(verify.zipfile, 'ZipFile') as opened:
            archive = opened.return_value.__enter__.return_value
            archive.testzip.return_value = None
            # Explicit directories may appear after their contents.
            archive.infolist.return_value = [ZipInfo(name) for name in required + ['encodings/']]
            verify.check_stdlib(b'')
            for names in (required + ['JSON/__init__.py'], required + ['中文\x00.py'],
                          required + [''], required + ['nested//'], required[1:] + ['ENCODINGS/__init__.py'],
                          required[1:] + ['encodings/__init__.py/'], required + ['JSON']):
                with self.subTest(last=names[-1]), self.assertRaises(verify.Invalid):
                    archive.infolist.return_value = [ZipInfo(name) for name in names]
                    verify.check_stdlib(b'')
            archive.testzip.assert_called_once()

    def test_runtime_pins_reject_duplicates_missing_names_and_bad_hashes(self):
        pins = (PACK / 'runtime-win312.sha256').read_text(encoding='ascii')
        self.assertEqual(set(verify.REQUIRED_RUNTIME), set(verify.ORIGINAL_RUNTIME) | {'python312.zip', 'python312._pth'})
        for name in verify.ORIGINAL_RUNTIME:
            line = next(line for line in pins.splitlines() if line.endswith('  ' + name))
            for bad in ('', line[1:], line + '\n' + line.replace(name, name.upper())):
                changed = pins.replace(line + '\n', bad + '\n' if bad else '')
                with self.subTest(name=name, line=bad), patch.object(Path, 'read_text', return_value=changed):
                    with self.assertRaises(verify.Invalid):
                        verify.original_runtime()
        for extra in ('python312.zip', 'python312._pth', 'other.dll'):
            with self.subTest(extra=extra), patch.object(Path, 'read_text', return_value=pins + '0' * 64 + '  ' + extra):
                with self.assertRaises(verify.Invalid):
                    verify.original_runtime()

    def test_docs_agree_with_source_and_windows_entry_points(self):
        readme = self.files['README.md']
        self.assertEqual(readme, (PACK.parent / 'README.md').read_bytes())
        for name in ('README.md', 'ARCHITECTURE.md'):
            documented = set(re.findall(r'\b[A-Z][A-Z_0-9]+\b', self.files[name].decode('utf-8')))
            self.assertEqual(verify.PUBLIC_SETTINGS - documented, set(), name)
            documentation = self.files[name].decode('utf-8')
            for term in ('python -B -W default windows-pack/verify.py --offline', '--report-json', '--compare-reports',
                         '--compare-trends', '--verify-evidence', 'qa-a23/', '--mixed --minutes 15', 'rss_plateau',
                         '--mixed-minutes', '--mixed-rounds', 'baseline_sha256', 'workload_sha256',
                         '500 ms', '50%', '0.25 MiB/min', '4 MiB', f'1–{verify._MAX_BASELINES}',
                         f'{len(verify._STAGES)} stages', f'{len(verify.OFFLINE_CASES)} named tests'):
                self.assertIn(term, documentation, name)
        architecture = self.files['ARCHITECTURE.md'].decode('utf-8')
        self.assertIn(', '.join(f'`{stage}`' for stage in verify._STAGES), architecture)
        matrix = re.findall(r'^\| `(test_\w+)` \| (\d+) \|', architecture, re.M)
        counts = Counter(case.split('.')[1] for case in verify.OFFLINE_CASES)
        self.assertEqual(sorted(matrix), sorted((key, str(n)) for key, n in counts.items()))
        for name in ('README.md', 'ARCHITECTURE.md', 'OPTIMIZATION_NOTES.md'):
            for path in re.findall(r'\x60(backend/[^\s\x60]+\.py)\x60', self.files[name].decode('utf-8')):
                self.assertIn(path, self.files, name)
        installer = (PACK / 'installer' / (verify.TITLE + '.nsi')).read_text(encoding='utf-8-sig')
        launcher = (PACK / 'launcher' / 'launcher.go').read_text(encoding='utf-8')
        self.assertIn(f'!define PRODUCT "{verify.TITLE}"', installer.splitlines())
        self.assertIn('RequestExecutionLevel user', installer.splitlines())
        self.assertRegex(launcher, rf'\bproduct\s*=\s*"{re.escape(verify.TITLE)}"')
        self.assertRegex(launcher, r'\baddress\s*=\s*"127\.0\.0\.1:8000"')
        for term in (verify.EXE, verify.ZIP_NAME, verify.TITLE + ' Setup.exe', 'http://127.0.0.1:8000/'):
            self.assertIn(term, readme.decode('utf-8'))


class OfflineGateTests(unittest.TestCase):
    def setUp(self):
        self.audit = self.enterContext(patch.object(verify, 'audit'))
        # Scope the runner spy to verify. A cold platform import can run Windows
        # "ver" through the shared subprocess module while loading soak tests.
        self.run = Mock()
        runner = SimpleNamespace(run=self.run, DEVNULL=verify.subprocess.DEVNULL,
                                 TimeoutExpired=verify.subprocess.TimeoutExpired)
        self.enterContext(patch.object(verify, 'subprocess', runner))
        self.summary = f'Ran {len(verify.OFFLINE_CASES)} tests in 0.123s\n\nOK\n'
        self.timings = ''.join(f'A23_CASE {i} passed 3141592\n' for i in range(len(verify.OFFLINE_CASES)))
        self.run.return_value = Mock(returncode=0, stdout=self.timings, stderr=self.summary)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.enterContext(patch('builtins.print'))

    def test_offline_runs_only_selected_checks_without_build_or_user_configuration(self):
        with patch.dict(os.environ, OPENAI_API_KEY='private', A23_DATABASE_URL='private', PYTHONPATH='private'):
            verify.main(['--offline'])
        self.audit.assert_not_called()
        self.run.assert_called_once()
        args, opts = self.run.call_args
        self.assertEqual(args[0], [sys.executable, '-B', '-W', 'default', '-m', 'unittest', '-v', *verify.OFFLINE_CASES])
        self.assertEqual(opts['cwd'], verify.SOURCE)
        self.assertGreater(opts['timeout'], 0)
        self.assertFalse({'OPENAI_API_KEY', 'A23_DATABASE_URL', 'PYTHONPATH'} & opts['env'].keys())
        self.assertEqual(opts['env']['PYTHON_DOTENV_DISABLED'], '1')
        scratch = Path(opts['env']['TEMP'])
        self.assertEqual(scratch.parent, PACK.parent)
        self.assertFalse(scratch.exists())

        cases = verify.OFFLINE_CASES
        self.assertEqual(len(cases), len(set(cases)))
        for must_cover in ('test_product_imports_have_windows_distributions', 'test_windows_metadata_matches_lock',
                           'test_every_registered_api_requires_authentication', 'test_csv_prefixes_preserve_json',
                           'test_audit_snapshot_replay_and_current_exports', 'test_audit_snapshot_rejects_untrusted',
                           'test_financial_snapshot_engine_diff_and_legacy_replay',
                           'test_exact_refund_pages_exports_and_historical_precision',
                           'test_refund_editor_reserves_other_credits_and_checks_exact_draft_before_revision',
                           'test_refund_filters_and_suggestions_reserve_balances_across_the_full_ledger',
                           'test_concurrent_refund_merge_rechecks_balances_before_any_write',
                           'test_paged_remote_split_blocks_receipt_reduction_and_snapshot_key_bypass',
                           'test_compound_crashes_locked_file_and_disk_full_retry',
                           'test_transient_inventory_failures_preserve_pending_proof',
                           'test_concurrent_child_cleanups_have_one_owner',
                           'test_two_kills_reconcile_cumulative_deletions_once',
                           'test_recovery_write_failure_rolls_back_and_releases_gate',
                           'test_kill_before_first_checkpoint_is_reconciled_once_at_startup',
                           'test_kill_mid_segment_reconciles_disk_then_retry_protects_new_references',
                           'test_finance_engine_golden_fingerprint',
                           'test_audit_export_combines_both_views', 'test_multisheet_source_labels_preserve_user_headers'):
            self.assertTrue(any(must_cover in case for case in cases), must_cover)
        for case in cases:
            self.assertRegex(case, r'^tests\.test_\w+\.\w+\.test_\w+$')
            self.assertNotIn('OfflineGateTests', case)

    def test_offline_case_names_resolve_without_importing_the_application(self):
        selected = set(verify.OFFLINE_CASES)
        for module in {case.split('.')[1] for case in selected}:
            path = verify.SOURCE / 'tests' / f'{module}.py'
            for cls in ast.parse(path.read_bytes(), filename=path.name).body:
                if isinstance(cls, ast.ClassDef):
                    for method in cls.body:
                        if isinstance(method, ast.FunctionDef):
                            selected.discard(f'tests.{module}.{cls.name}.{method.name}')
        self.assertFalse(selected)
        with patch.object(verify, 'OFFLINE_CASES', ('tests.test_nonexistent.MyClass.test_one',)):
            with self.assertRaisesRegex(verify.Invalid, 'test_nonexistent'):
                verify.main(['--offline'])
        self.run.assert_not_called()

    def test_byte_mismatch_and_bad_lock_fail_before_child_tests(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(verify, 'SOURCE', Path(folder) / 'demo'):
            readme = Path(folder) / 'README.md'
            readme.write_bytes(b'a\r\n')
            with patch.object(verify, 'read_product', return_value={'README.md': b'a\n'}):
                with self.assertRaisesRegex(verify.Invalid, 'README.md'):
                    verify.main(['--offline'])
            files = {'README.md': readme.read_bytes(), 'requirements.txt': b'changed'}
            with patch.object(verify, 'read_product', return_value=files):
                with self.assertRaisesRegex(verify.Invalid, '依赖锁'):
                    verify.main(['--offline'])
        self.run.assert_not_called()
        self.audit.assert_not_called()

    def test_child_failures_skips_warnings_and_incomplete_runs_block_preflight(self):
        for code, stderr in ((1, 'FAIL: test_example\nprivate'), (0, self.summary.replace('OK', 'OK (skipped=1)')),
                             (0, 'ResourceWarning: private\n' + self.summary), (0, ''), (0, 'OK')):
            self.run.return_value = Mock(returncode=code, stdout='', stderr=stderr)
            with self.subTest(output=stderr), self.assertRaises(verify.Invalid) as failure:
                verify.main(['--offline'])
            self.assertNotIn('private', str(failure.exception))
            self.assertFalse(Path(self.run.call_args.kwargs['env']['TEMP']).exists())
        self.run.side_effect = verify.subprocess.TimeoutExpired('unittest', 120)
        with self.assertRaisesRegex(verify.Invalid, '超时'):
            verify.main(['--offline'])
        self.assertFalse(Path(self.run.call_args.kwargs['env']['TEMP']).exists())
        self.audit.assert_not_called()

    def test_existing_artifact_modes_are_unchanged_and_exclusive(self):
        with patch.object(sys, 'stderr'), self.assertRaises(SystemExit) as rejected:
            verify.main(['--offline', '--dist', 'unused'])
        self.assertEqual(rejected.exception.code, 2)
        self.audit.assert_not_called()
        for args in ([], ['--dist', 'unused']):
            with patch.object(sys, 'stderr'), self.assertRaises(SystemExit) as rejected:
                verify.main([*args, '--report-json', str(self.folder / 'report.json')])
            self.assertEqual(rejected.exception.code, 2)
            self.audit.assert_not_called()
            self.assertFalse((self.folder / 'report.json').exists())
        for args, directory, frozen in (([], PACK / 'dist', True), (['--dist', 'unused'], Path('unused'), False)):
            verify.main(args)
            self.audit.assert_called_with(directory / verify.TITLE, directory / verify.ZIP_NAME, require_frozen=frozen)
        self.run.assert_not_called()

    def report(self, name, failed=False, plan=()):
        path = self.folder / (name + '.json')
        args = ['--offline', '--report-json', str(path), *plan]
        if failed:
            with self.assertRaises(verify.Invalid) as ctx:
                verify.main(args)
            self.assertNotIn('private-test', str(ctx.exception))
        else:
            verify.main(args)
        self.audit.assert_not_called()
        text = path.read_text(encoding='utf-8')
        self.assertNotRegex(text, r'[/\\]|private-test|Bearer|Traceback|OPENAI_API_KEY')
        data = json.loads(text)
        self.assertEqual(data['schema_version'], 3)
        self.assertEqual(data['workload_sha256'], verify.digest(json.dumps(
            data['workload'], sort_keys=True, separators=(',', ':')).encode()))
        self.assertEqual(data['status'], 'failed' if failed else 'passed')
        self.assertRegex(data['baseline_sha256'], '^[0-9a-f]{64}$')
        self.assertGreaterEqual(data['duration_ms'], 0)
        if data['baseline_complete']:
            self.assertEqual(set(data['manifest']), {'sources', 'dependencies'})
            for entries in data['manifest'].values():
                self.assertTrue(entries)
                for checksum in entries.values():
                    self.assertRegex(checksum, '^[0-9a-f]{64}$')
        else:
            self.assertIsNone(data['manifest'])
        self.assertEqual(set(data['checks']), set(verify.OFFLINE_CASES) | set(verify._STAGES))
        for check in data['checks'].values():
            self.assertIn(check['status'], {'passed', 'not_run', 'failed', 'skipped'})
            if check['status'] == 'not_run':
                self.assertIsNone(check['duration_ms'])
            else:
                self.assertGreaterEqual(check['duration_ms'], 0)
            self.assertEqual(bool(check['reason']), check['status'] in {'failed', 'skipped'})
        return data

    def compare(self, baseline, current, blocked=False):
        return self.compare_groups([baseline, current], blocked=blocked)

    def compare_groups(self, reports=(), trends=(), blocked=False):
        args, paths = [], []
        for option, items in (('--compare-reports', reports), ('--compare-trends', trends)):
            if items:
                args.append(option)
                for data in items:
                    path = self.folder / f'样本-private-test-{len(paths)}.json'
                    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
                    paths.append(path)
                    args.append(str(path))
        originals = [path.read_bytes() for path in paths]
        self.output.reset_mock()
        message = ''
        with patch.object(verify, 'read_product', side_effect=AssertionError), \
                patch.object(verify, 'offline_preflight', side_effect=AssertionError):
            if blocked:
                with self.assertRaises(verify.Invalid) as error:
                    verify.main(args)
                message = str(error.exception)
            else:
                verify.main(args)
        self.audit.assert_not_called()
        self.assertEqual(originals, [path.read_bytes() for path in paths])
        output = '\n'.join([*(call.args[0] for call in self.output.call_args_list), message])
        self.assertNotRegex(output, r'[/\\]|private-test|Bearer|Traceback|OPENAI_API_KEY')
        return output

    def test_compare_uses_independent_medians_and_preserves_half_microsecond_boundaries(self):
        baseline = self.report('baseline')

        def run(total, single):
            sample = deepcopy(baseline)
            sample['duration_ms'] = total
            sample['checks']['suite']['duration_ms'] = single
            return sample

        # The total and the per-check outlier are intentionally on different runs.
        baselines = [run(3000, 200), run(6000, 1000), run(4000, 1200)]
        self.assertIn('中位数 4000.0000', self.compare_groups([*baselines, run(5999, 1499)]))
        output = self.compare_groups([*reversed(baselines), run(6000, 1500)], blocked=True)
        self.assertIn('耗时回归 suite 1000.0000 ms', output)
        self.assertIn('耗时回归 总计 4000.0000 ms', output)
        # Neither rounding a half microsecond up nor down should change the verdict.
        even = [run(4000, 1000), run(4000, 1000.001)]
        self.compare_groups([*even, run(4000, 1500)])
        output = self.compare_groups([*even, run(4000, 1500.001)], blocked=True)
        self.assertIn('耗时回归 suite 1000.0005 ms', output)

    def test_compare_refuses_mixed_or_failed_baselines_and_repeated_paths(self):
        good = self.report('baseline')
        variants = [dict(good, baseline_sha256='0' * 64), dict(good, status='failed'),
                    dict(good, checks={**good['checks'], 'private-test': good['checks']['suite']}),
                    deepcopy(good), deepcopy(good), deepcopy(good)]
        variants[3]['manifest']['dependencies']['private-test'] = 'a' * 64
        variants[4]['checks']['suite'].update(status='failed', reason='private-test')
        variants[5] = self.legacy_report(good)
        for i, bad in enumerate(variants):
            with self.subTest(index=i):
                self.assertIn('基准', self.compare_groups([good, bad, good], blocked=True))
        path = str(self.folder / 'baseline.json')
        for option in ('--compare-reports', '--compare-trends'):
            for repeated in ([path, path], [path, path, str(self.folder / 'current.json')],
                             [path, str(self.folder / 'extra.json'), path]):
                with self.assertRaisesRegex(verify.Invalid, '重复'):
                    verify.main([option, *repeated])
            for arguments in ([path], [path] * 18, [path, path, option, path, path]):
                with patch.object(sys, 'stderr'), self.assertRaises(SystemExit) as error:
                    verify.main([option, *arguments])
                self.assertEqual(error.exception.code, 2)
        self.compare_groups([good] * 17)
        for option in (['--offline'], ['--dist', 'unused'], ['--report-json', path]):
            with patch.object(sys, 'stderr'), self.assertRaises(SystemExit) as error:
                verify.main(['--compare-trends', path, path, *option])
            self.assertEqual(error.exception.code, 2)
        self.audit.assert_not_called()

    @staticmethod
    def legacy_trend(slope=1.25):
        mib = 1024 * 1024
        return dict(schema_version=1, measured_rounds=100, elapsed_seconds=300, poll_samples=15000,
                    tail_rss_samples=50, tail_rss_slope_mib_per_min=slope,
                    peak_cached_sheets=32, max_temporary_entries=0,
                    rss_bytes=dict(baseline=300*mib, peak=355*mib, final=312*mib,
                                   drop_from_peak=43*mib, change_from_baseline=12*mib),
                    win32_handles=dict(baseline=296, peak=311, final=287, drop_from_peak=24, change_from_baseline=-9),
                    sqlite_bytes=dict(baseline_after=200000, final_before=8331072, final_after=8200000,
                                      final_reclaimed=131072, final_wal=0, final_shm=32768, max_wal_after=0))

    def test_compare_trends_combines_numeric_medians_and_normalizes_database_growth(self):
        old = [self.trend(v) for v in (0.5, 2, 1)]
        current = self.trend(-0.078912)
        current.update(elapsed_seconds=1200, measured_rounds=200, poll_samples=32000, rss_plateau=None)
        current['rss_segments']['early']['samples'] += 100
        current['sqlite_bytes'].update(final_before=16331072, final_after=16200000)
        text = self.compare_groups(trends=[*old, current])
        self.assertIn('时长、轮数或采样次数不同', text)
        self.assertIn('1.000000 -> -0.078912 (-1.078912)', text)
        self.assertIn('压缩后每轮平均净增（字节） 80000 -> 80000', text)
        self.assertIn('Win32 句柄净增 -9 -> -9', text)
        self.assertIn('峰值回落 43.000', text)
        missing = dict(current, rss_bytes=None, win32_handles=None, tail_rss_samples=0, tail_rss_slope_mib_per_min=None)
        missing['rss_segments'] = {
            key: dict(samples=0, span_seconds=0, slope_mib_per_min=None, range_bytes=None)
            for key in verify._SEGMENTS}
        text = self.compare_groups(trends=[old[0], missing, current])
        self.assertIn('斜率（MiB 每分钟） 不可比，基准有效 1 份，本次可用', text)
        self.assertIn('Win32 句柄峰值 不可比', text)
        self.assertIn('本次缺失', self.compare_groups(trends=[current, missing]))
        self.run.assert_not_called()

    def test_compare_trends_checks_existing_budgets_and_does_not_mask_either_failure(self):
        good = self.trend()
        mib = 1024 * 1024
        for key, fields, expected in [
                ('rss_bytes', dict(final=333*mib, drop_from_peak=22*mib, change_from_baseline=33*mib), 'RSS 增长'),
                ('rss_bytes', dict(peak=396*mib, drop_from_peak=84*mib), 'RSS 增长'),
                ('win32_handles', dict(peak=377, drop_from_peak=90), '句柄增长'),
                ('win32_handles', dict(peak=313, final=313, change_from_baseline=17, drop_from_peak=0), '句柄增长'),
                ('sqlite_bytes', dict(max_wal_after=65536), 'WAL 残留')]:
            bad = deepcopy(good)
            bad[key].update(fields)
            self.assertIn(expected, self.compare_groups(trends=[good, bad], blocked=True))
            self.assertIn('资源基准', self.compare_groups(trends=[bad, good], blocked=True))
        self.assertIn('缓存超限', self.compare_groups(trends=[good, dict(good, peak_cached_sheets=33)], blocked=True))
        old = self.report('ok')
        good['baseline_sha256'] = old['baseline_sha256']
        bad = dict(good, max_temporary_entries=1)
        self.assertIn('资源趋势', self.compare_groups([old, old], [good, good]))
        self.assertIn('临时目录', self.compare_groups([old, old], [good, bad], blocked=True))
        text = self.compare_groups([old, dict(old, status='failed')], [good, bad], blocked=True)
        self.assertIn('报告对比未通过', text)
        self.assertIn('资源趋势检查未通过', text)

    def test_compare_trends_rejects_untrusted_and_inconsistent_data_without_echo(self):
        good = self.trend()
        errors = [b'private-test', b' ' * verify._MAX_REPORT + b'{}', b'{"private-test":0,"private-test":0}',
                  dict(good, schema_version=True), dict(good, schema_version=2), dict(good, measured_rounds=0),
                  dict(good, elapsed_seconds=float('inf')), dict(good, tail_rss_slope_mib_per_min=float('nan')),
                  dict(good, tail_rss_samples=1), dict(good, max_temporary_entries=-1), dict(good, rss_bytes=1),
                  dict(good, win32_handles={'private-test': 0}), dict(good, private='Bearer private-test'),
                  dict(good, rss_bytes=dict(good['rss_bytes'], final=1)),
                  dict(good, sqlite_bytes=dict(good['sqlite_bytes'], final_wal=42)),
                  dict(good, sqlite_bytes=dict(good['sqlite_bytes'], final_reclaimed=0))]
        for index, bad in enumerate(errors):
            with self.subTest(index=index):
                self.assertIn('格式无效', self.compare_groups(trends=[bad, good], blocked=True))
                self.assertIn('格式无效', self.compare_groups(trends=[good, bad], blocked=True))
        self.run.assert_not_called()

    @classmethod
    def trend(cls, slope=1.25):
        return dict(cls.segmented_trend(), tail_rss_slope_mib_per_min=slope)

    @classmethod
    def segmented_trend(cls, slope=0.25, plateau=True):
        data = cls.legacy_trend()
        data.update(verify.mixed_settings(minutes=15, rounds=3))
        data.update(schema_version=3, baseline_sha256='a' * 64, elapsed_seconds=900, rss_plateau=plateau, rss_segments={
            'early': dict(samples=35, span_seconds=288, slope_mib_per_min=2.5, range_bytes=15 * verify._MIB),
            'middle': dict(samples=35, span_seconds=270, slope_mib_per_min=-0.5, range_bytes=5 * verify._MIB),
            'late': dict(samples=30, span_seconds=240, slope_mib_per_min=slope, range_bytes=4 * verify._MIB),
        })
        return data

    def test_compare_segments_uses_medians_and_handles_partial_samples(self):
        old = [self.segmented_trend(value, flag) for value, flag in ((1.2, False), (-.25, True), (.125, True))]
        new = self.segmented_trend(-.250001, False)
        text = self.compare_groups(trends=[*old, new])
        self.assertIn('后段 RSS 斜率（MiB 每分钟） 0.125000 -> -0.250001 (-0.375001)', text)
        self.assertIn('后段 RSS 极差（MiB） 4.000', text)
        self.assertIn('基准达到 2 份，未达到 1 份，不可判定 0 份，本次未达到', text)
        missing = self.segmented_trend(plateau=None)
        missing['rss_segments']['early'] = dict(samples=0, span_seconds=0, slope_mib_per_min=None, range_bytes=None)
        missing['rss_segments']['middle'] = dict(samples=1, span_seconds=0, slope_mib_per_min=None, range_bytes=0)
        missing.update(rss_bytes=None, tail_rss_samples=31)
        missing['rss_segments']['late']['span_seconds'] = 239.999
        text = self.compare_groups(trends=[new, missing])
        self.assertIn('中段 RSS 斜率（MiB 每分钟） 不可比', text)
        self.assertIn('本次不可判定', text)
    def test_compare_rejects_inconsistent_or_private_segment_fields_and_incorrect_plateau_flags(self):
        good = self.segmented_trend()
        current = deepcopy(good)
        current['rss_segments']['late']['range_bytes'] += 1
        current['rss_plateau'] = False
        self.assertIn('本次未达到', self.compare_groups(trends=[good, current]))
        bad = [dict(good, rss_plateau=f) for f in (None, False, 1, 'private-test')]
        bad.extend([dict(good, schema_version=1), dict(good, measured_rounds=99), dict(good, tail_rss_samples=29),
                    dict(good, tail_rss_samples=66), dict(good, rss_segments={'private-test': 'Bearer private-test'})])
        for patch_ in (dict(samples=False), dict(samples=0), dict(samples=-1), dict(span_seconds=300.002),
                       dict(span_seconds=0), dict(span_seconds=239), dict(span_seconds=240.0001),
                       dict(slope_mib_per_min=None), dict(slope_mib_per_min=float('inf')),
                       dict(slope_mib_per_min=0.2500001), dict(range_bytes='private-test'),
                       dict(range_bytes=0), dict(range_bytes=4*verify._MIB + 1), dict(private='private-test')):
            entry = deepcopy(good)
            entry['rss_segments']['late'].update(patch_)
            bad.append(entry)
        for i, entry in enumerate(bad):
            with self.subTest(index=i):
                self.assertIn('格式无效', self.compare_groups(trends=[entry, good], blocked=True))
                self.assertIn('格式无效', self.compare_groups(trends=[good, entry], blocked=True))

    def test_compare_uses_verified_manifest_and_detects_wheel_changes_at_same_version(self):
        baseline = self.report('baseline')
        files = verify.read_product()
        self.assertEqual(baseline['manifest']['sources']['demo.demo.html'], verify.digest(files['demo.html']))
        self.assertIn('test_quality_rules.py', baseline['manifest']['sources'])
        lock = verify.REQUIREMENTS_LOCK.read_text(encoding='utf-8')
        fastapi = next(line for line in lock.splitlines() if line.startswith('fastapi=='))
        replacement = fastapi.split(':')[0] + ':' + '0' * 64
        changed = lock.replace(fastapi, replacement) + 'private-test==1 --hash=sha256:' + 'a' * 64 + '\n'
        wheel = 'wheel.' + verify.digest(b'fastapi')
        self.assertEqual(baseline['manifest']['dependencies'][wheel], verify.digest(fastapi.encode()))
        files['demo.html'] += b'\n'
        local_lock = self.folder / verify.REQUIREMENTS_LOCK.name
        local_lock.write_bytes(changed.encode())
        with patch.object(verify, 'REQUIREMENTS_LOCK', local_lock), patch.object(verify, 'read_product', return_value=files):
            current = self.report('next')
        self.assertEqual(current['manifest']['dependencies'][wheel], verify.digest(replacement.encode()))
        # The real gate also compares durations. Freeze these for deterministic manifest assertions.
        current.update(checks=deepcopy(baseline['checks']), duration_ms=baseline['duration_ms'])
        self.assertIn('输入指纹一致', self.compare(baseline, baseline))
        details = self.compare(baseline, current)
        for term in ('输入指纹已变更', '源码变更', 'demo.demo.html', '依赖变更',
                     verify.REQUIREMENTS_LOCK.name, wheel[:22], '依赖新增'):
            self.assertIn(term, details)
        self.assertIn('依赖移除', self.compare(current, baseline))
        current['manifest']['sources']['private-test'] = 'f' * 64
        del current['manifest']['sources']['verify.py']
        details = self.compare(baseline, current)
        self.assertIn('源码新增', details)
        self.assertIn('源码移除 (1) verify.py', details)

    def test_compare_fails_on_missing_or_regressed_checks_and_redacts_unknown_names(self):
        baseline = self.report('baseline')
        current = deepcopy(baseline)
        key = 'private-test C:\\Users\\private-test'
        current['checks'][key] = dict(status='passed', duration_ms=0, reason=None)
        label = '#' + verify.digest(key.encode())[:16]
        self.assertIn('检查新增 ' + label, self.compare(baseline, current))
        self.assertIn('检查缺失 ' + label, self.compare(current, baseline, blocked=True))
        case = verify.OFFLINE_CASES[-1]
        for state in ('skipped', 'not_run', 'failed'):
            item = dict(status=state, duration_ms=None if state == 'not_run' else 10,
                        reason=None if state == 'not_run' else 'OPENAI_API_KEY=private-test')
            current['checks'][case] = item
            current['checks'][key] = item
            with self.subTest(state=state):
                # A stale top-level 'passed' cannot override the per-case evidence.
                output = self.compare(baseline, current, blocked=True)
                self.assertIn('检查退化 ' + case + ' ' + state, output)
                self.assertIn('检查退化 ' + label, output)
                self.assertIn('基准报告', self.compare(current, baseline, blocked=True))
        failed = dict(baseline, status='failed')
        self.assertIn('未通过', self.compare(baseline, failed, blocked=True))
        with patch.object(verify, 'read_product', side_effect=verify.Invalid('private-test')):
            failed = self.report('failed', failed=True)
        output = self.compare(baseline, failed, blocked=True)
        self.assertIn('不完整', output)
        self.assertIn('检查退化 product failed', output)
        self.assertNotIn('源码移除', output)

    def test_compare_requires_relative_and_absolute_slowdown_per_check_and_overall(self):
        baseline = self.report('baseline')
        for old, new, blocked in [(0, 499.999, False), (2000, 2999.999, False), (1000, 1500, True),
                                  (1000.002, 1500.003, True), (1000.002, 1500.002, False),
                                  (0.001, 500.001, True), (0.001, 500.0, False),
                                  (10, 510, True), (0, 500, True), (2800, 2000, False)]:
            with self.subTest(old=old, new=new):
                baseline['checks']['suite']['duration_ms'] = old
                current = deepcopy(baseline)
                current['checks']['suite']['duration_ms'] = new
                output = self.compare(baseline, current, blocked=blocked)
                self.assertEqual('耗时回归 suite ' in output, blocked)
        baseline['duration_ms'] = 4000
        current = dict(baseline, duration_ms=6000)
        self.assertIn('耗时回归 总计', self.compare(baseline, current, blocked=True))

    @staticmethod
    def legacy_report(current):
        return {k: (1 if k == 'schema_version' else v) for k, v in current.items()
                if k not in ('manifest', 'workload', 'workload_sha256')}

    def test_compare_legacy_reports_and_reject_manifest_downgrade(self):
        current = self.report('current')
        legacy = self.legacy_report(current)
        for other in (legacy, current):
            self.assertIn('旧版报告', self.compare(legacy, other))
        self.assertIn('丢失逐项清单', self.compare(current, legacy, blocked=True))
        old = deepcopy(legacy)
        del old['checks']['suite']
        self.assertIn('检查缺失 suite', self.compare(legacy, old, blocked=True))

    def test_compare_invalid_reports_are_rejected_without_echo(self):
        baseline = self.report('baseline')
        malformed = [b'private-test', b'\xff', b'[' * 1500 + b']' * 1500, b' ' * verify._MAX_REPORT + b'{}',
                     b'{"checks": {}, "checks": []}', None, [], {}, dict(baseline, schema_version=True),
                     dict(baseline, schema_version=4), dict(baseline, baseline_sha256='private-test'),
                     dict(baseline, checks={}), dict(baseline, checks={'case': 1}),
                     dict(baseline, duration_ms=True), dict(baseline, duration_ms=-1),
                     dict(baseline, duration_ms=float('inf')), dict(baseline, duration_ms=float('nan')),
                     dict(baseline, manifest=None), dict(baseline, manifest={'sources': {'private-test': 0}})]
        for bad in (dict(status='unknown'), dict(duration_ms=None), dict(duration_ms=float('inf')),
                    dict(reason='private-test')):
            invalid = deepcopy(baseline)
            invalid['checks']['suite'].update(bad)
            malformed.append(invalid)
        duplicate = json.dumps(baseline).replace('"schema_version": 3', '"schema_version": 1, "schema_version": 3')
        malformed.append(duplicate.encode())
        for i, invalid in enumerate(malformed):
            with self.subTest(index=i):
                self.assertIn('格式无效', self.compare(baseline, invalid, blocked=True))
                self.assertIn('格式无效', self.compare(invalid, baseline, blocked=True))

    def test_compare_exclusive_modes_paths_and_no_build(self):
        args = ['--compare-reports', 'private-test.json', 'now.json']
        for cmd in [args[:-1], [*args, '--offline'], [*args, '--dist', 'x'], [*args, '--report-json', 'x.json']]:
            with self.subTest(cmd=cmd), patch.object(sys, 'stderr'), self.assertRaises(SystemExit) as ctx:
                verify.main(cmd)
            self.assertEqual(ctx.exception.code, 2)
        for path in ('private-test.json', 'aux.json', 'data.json:alt.json', '.env.json', 'a.local.json'):
            with self.subTest(path=path), self.assertRaisesRegex(verify.Invalid, '报告不可读取') as ctx:
                verify.main(['--compare-reports', str(self.folder / path), args[-1]])
            self.assertNotIn('private-test', str(ctx.exception))
        with patch.object(Path, 'resolve', return_value=self.folder / 'linked'), self.assertRaises(verify.Invalid):
            verify.main(args)
        report = self.folder / 'base.json'
        report.write_bytes(b'{}')
        for attrs, count in [(0, 2), (stat.FILE_ATTRIBUTE_REPARSE_POINT, 1)]:
            info = Mock(st_mode=stat.S_IFREG, st_nlink=count, st_file_attributes=attrs)
            with patch.object(Path, 'lstat', return_value=info), patch.object(Path, 'open') as opened, \
                    self.assertRaises(verify.Invalid):
                verify.compare_reports(report, self.folder / 'current.json')
            opened.assert_not_called()
        self.run.assert_not_called()
        self.audit.assert_not_called()

    def evidence(self, report, trend=None, blocked=False):
        paths = []
        for i, data in enumerate([report] if trend is None else [report, trend]):
            path = self.folder / f'证据-private-test-{i}.json'
            path.write_bytes(json.dumps(data, indent=2).encode('utf-8-sig'))
            paths.append(path)
        originals = [path.read_bytes() for path in paths]
        args = ['--verify-evidence', *map(str, paths)]
        self.run.reset_mock()
        self.output.reset_mock()
        with patch.object(verify, 'read_product', side_effect=AssertionError):
            if blocked:
                with self.assertRaises(verify.Invalid) as error:
                    verify.main(args)
                self.output.assert_not_called()  # Do not attest only the first of two files.
                output = str(error.exception)
            else:
                verify.main(args)
                output = '\n'.join(call.args[0] for call in self.output.call_args_list)
                for data in originals:
                    self.assertIn(verify.digest(data), output)
        self.assertNotRegex(output, r'[/\\]|private-test|Bearer|Traceback|OPENAI_API_KEY')
        self.assertEqual(originals, [path.read_bytes() for path in paths])
        self.run.assert_not_called()
        self.audit.assert_not_called()
        return output

    def test_read_only_evidence_check_hashes_exact_bytes_and_requires_bound_trend(self):
        good = self.report('passed')
        self.assertNotIn('归档资源趋势', self.evidence(good))
        for trend in (self.trend(), self.segmented_trend(0.9, False)):
            trend['baseline_sha256'] = good['baseline_sha256']
            self.assertIn('归档资源趋势 SHA256', self.evidence(good, trend))
        self.assertIn('临时目录', self.evidence(good, dict(trend, max_temporary_entries=1), blocked=True))
        self.assertIn('格式无效', self.evidence(good, dict(self.trend(), host='private-test'), blocked=True))

    def test_expected_plan_only_changes_workload_fingerprint_and_sampler_uses_same_inputs(self):
        from tests.test_batch_soak import SoakPlan, _mixed_binding
        default = self.report('default')
        self.assertEqual(default['workload']['minutes'], 15)
        self.assertEqual(default['baseline_sha256'], verify.mixed_baseline())
        for module in verify._MIXED_MODULES:
            path = verify.SOURCE / 'tests' / f'{module}.py'
            self.assertEqual(default['manifest']['sources'][path.name], verify.digest(path.read_bytes()))
        timed = self.report('timed', plan=['--mixed-minutes', '3'])
        fixed = self.report('fixed', plan=['--mixed-rounds', '3'])
        self.assertEqual({r['baseline_sha256'] for r in (default, timed, fixed)}, {default['baseline_sha256']})
        self.assertEqual(len({r['workload_sha256'] for r in (default, timed, fixed)}), 3)
        with patch('tracemalloc.is_tracing', return_value=False):
            for report, minutes in [(timed, 3), (fixed, 0)]:
                binding = _mixed_binding(SoakPlan(mixed=True, minutes=minutes))
                self.assertEqual({k: report[k] for k in binding}, binding)
        # Presence of an expected plan must never trigger a real soak in preflight.
        self.assertEqual(self.run.call_count, 3)
        self.assertEqual(tuple(self.run.call_args.args[0][-len(verify.OFFLINE_CASES):]), verify.OFFLINE_CASES)

    def test_mixed_plan_flags_are_bounded_and_exclusive_before_any_file_write(self):
        target = self.folder / 'not-created.json'
        flags = ['--offline', '--report-json', str(target)]
        timed, fixed = '--mixed-minutes', '--mixed-rounds'
        for args in ([timed, '3'], ['--offline', fixed, '3'], [*flags, fixed, '3', timed, '4'],
                     [*flags, timed, '3', timed, '3'], [*flags, fixed, '3', fixed, '3'],
                     [*flags, timed, '0'], [*flags, timed, '61'], [*flags, fixed, '2'], [*flags, fixed, '101'],
                     [*flags, fixed, '３'], [*flags, timed, '01'], [*flags, fixed, '1e1']):
            with self.subTest(args=args), patch.object(sys, 'stderr'), self.assertRaises(SystemExit) as rejected:
                verify.main(args)
            self.assertEqual(rejected.exception.code, 2)
        self.assertFalse(target.exists())
        self.run.assert_not_called()
        self.audit.assert_not_called()
        self.assertEqual(self.report('max-time', plan=[timed, '60'])['workload']['minutes'], 60)
        self.assertEqual(self.report('max-count', plan=[fixed, '100'])['workload']['rounds'], 100)

    def test_combined_commands_bind_every_input_before_comparing_even_with_different_sample_counts(self):
        report = self.report('current')
        current = dict(self.trend(), baseline_sha256=report['baseline_sha256'])
        alternate = dict(current, **verify.mixed_settings(minutes=0, rounds=100))
        other = dict(current, baseline_sha256='b' * 64)
        good = self.compare_groups([report, report], [current, current, current])
        self.assertIn('资源趋势摘要核对完成', good)
        # A source change alone is still informational for report-only comparisons.
        self.assertIn('输入指纹已变更', self.compare(report, dict(report, baseline_sha256='b' * 64)))
        for wrong, label in [(other, '源码输入基线'), (alternate, '负载配置')]:
            self.assertIn(label, self.evidence(report, wrong, blocked=True))
            for reports, trends in [([], [wrong, current]), ([], [current, wrong, current]),
                                    ([], [current, wrong]), ([report, report], [wrong, wrong])]:
                result = self.compare_groups(reports, trends, blocked=True)
                self.assertIn(label, result)
                self.assertNotIn('资源趋势（', result)
            keys = ('baseline_sha256', 'workload', 'workload_sha256')
            mismatched_report = dict(report, **{k: wrong[k] for k in keys})
            result = self.compare_groups([report, mismatched_report], [current, current], blocked=True)
            self.assertIn(label, result)
        forged = deepcopy(report)
        forged['manifest']['sources']['test_batch_soak.py'] = 'c' * 64
        self.assertIn('指纹不一致', self.compare_groups([report, forged], [current, current], blocked=True))

    def test_tampered_mixed_settings_and_impossible_stop_conditions_are_not_evidence(self):
        good = self.report('bound')
        current = dict(self.trend(), baseline_sha256=good['baseline_sha256'])
        for change in [dict(workload=None), dict(workload_sha256='1' * 64), dict(workload_sha256=True),
                       dict(baseline_sha256='private-test'), dict(baseline_sha256=None),
                       dict(workload=dict(current['workload'], workers=4))]:
            bad = dict(current, **change)
            self.assertIn('格式无效', self.compare_groups(trends=[bad, current], blocked=True))
            self.assertIn('格式无效', self.evidence(good, bad, blocked=True))
            self.assertIn('格式无效', self.evidence(dict(good, **change), current, blocked=True))
        # A recomputed digest cannot authorize extra fields, float/bool
        # stand-ins for integer settings, or a different test protocol.
        for change in [dict(mode='private-test'), dict(workers=8.0), dict(warmup=True), dict(minutes=61),
                       dict(minutes=-1), dict(minutes=3, rounds=4), dict(minutes=0, rounds=101),
                       dict(minutes=0, rounds=2), dict(cache_sheets=31), dict(profile=0), dict(path='private-test')]:
            config = dict(current['workload'], **change)
            fields = dict(workload=config, workload_sha256=verify._fingerprint(config))
            bad = dict(current, **fields)
            self.assertIn('格式无效', self.compare_groups(trends=[bad, bad], blocked=True))
            self.assertIn('格式无效', self.evidence(dict(good, **fields), bad, blocked=True))
        for minutes, rounds in [(16, 3), (0, 99)]:
            short = dict(current, **verify.mixed_settings(minutes=minutes, rounds=rounds))
            self.assertIn('格式无效', self.compare_groups(trends=[short, short], blocked=True))
        for key in ('workload', 'workload_sha256', 'baseline_sha256'):
            bad = dict(current)
            del bad[key]
            self.assertIn('格式无效', self.compare_groups(trends=[current, bad], blocked=True))

    def test_unbound_archives_cannot_be_combined_or_compared_as_resources(self):
        # Reproduce the original v2 input list, before mixed modules were pinned.
        with patch.object(verify, '_MIXED_MODULES', set()):
            v2 = self.report('old')
        v2['schema_version'] = 2
        for key in ('workload', 'workload_sha256'):
            del v2[key]
        self.assertIn('归档验收报告 SHA256', self.evidence(v2))
        current = self.report('current')
        current.update(duration_ms=v2['duration_ms'], checks=v2['checks'])
        self.assertIn('输入指纹已变更', self.compare(v2, current))
        self.assertIn('丢失负载配置', self.compare(current, v2, blocked=True))
        latest = dict(self.trend(), baseline_sha256=current['baseline_sha256'])
        old = {k: v for k, v in latest.items() if k not in ('baseline_sha256', 'workload', 'workload_sha256')}
        old['schema_version'] = 2
        self.assertIn('旧版证据', self.evidence(v2, latest, blocked=True))
        for legacy in (self.legacy_trend(), old):
            for reports in ([legacy, legacy], [legacy, latest], [latest, legacy]):
                self.assertIn('旧版证据', self.compare_groups(trends=reports, blocked=True))
            self.assertIn('旧版证据', self.evidence(current, legacy, blocked=True))
            self.assertIn('旧版证据', self.evidence(v2, legacy, blocked=True))

    def test_evidence_requires_complete_known_cases_and_matching_source_dependency_fingerprints(self):
        good = self.report('good')
        legacy = self.legacy_report(good)
        bad = [legacy, dict(good, status='failed'), dict(good, baseline_complete=False, manifest=None),
               dict(good, baseline_sha256='a'*64)]
        for section, key in [('sources', 'verify.py'), ('dependencies', 'wheel.' + verify.digest(b'fastapi'))]:
            for action in ('remove', 'extra', 'change'):
                changed = deepcopy(good)
                group = changed['manifest'][section]
                if action == 'remove':
                    del group[key]
                elif action == 'extra':
                    group['private-test'] = 'a'*64
                else:
                    group[key] = 'f'*64
                bad.append(changed)
        missing, extra, regressed = (deepcopy(good) for _ in range(3))
        del missing['checks'][verify.OFFLINE_CASES[-1]]
        extra['checks']['private-test'] = good['checks']['suite']
        regressed['checks'][verify.OFFLINE_CASES[0]].update(status='failed', reason='Bearer private-test')
        for i, data in enumerate([*bad, missing, extra, regressed]):
            with self.subTest(index=i):
                self.evidence(data, blocked=True)
        with patch.object(verify, 'REQUIREMENTS_LOCK', self.folder / 'private-test.lock'):
            self.assertIn('归档报告清单', self.evidence(good, blocked=True))

    def test_evidence_mode_is_exclusive_and_duplicate_report_paths_block_writes(self):
        report, trend = str(self.folder / 'acceptance.json'), str(self.folder / 'trend.json')
        evidence = ['--verify-evidence', report]
        for args in (evidence*2, [*evidence, trend, trend], [*evidence, '--report-json', report],
                     [*evidence, '--offline'], [*evidence, '--dist', 'unused'],
                     [*evidence, '--compare-trends', report, trend], [*evidence, '--compare-reports', report, trend],
                     ['--offline', '--report-json', report, '--report-json', trend]):
            with self.subTest(args=args), patch.object(sys, 'stderr'), self.assertRaises(SystemExit) as error:
                verify.main(args)
            self.assertEqual(error.exception.code, 2)
        self.run.assert_not_called()
        self.audit.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_report_binds_inputs_not_paths_times_or_output(self):
        self.run.return_value.stdout += 'Bearer private-test C:\\Users\\private-test\n'
        with patch.dict(os.environ, OPENAI_API_KEY='private-test'):
            first = self.report('报告-private-test')
        self.assertTrue(first['baseline_complete'])
        self.assertEqual({check['status'] for check in first['checks'].values()}, {'passed'})
        for name in verify.OFFLINE_CASES:
            self.assertEqual(first['checks'][name]['duration_ms'], 3.141)
        self.run.return_value.stdout = self.timings.replace('3141592', '1')
        baseline = first['baseline_sha256']
        self.assertEqual(baseline, self.report('new')['baseline_sha256'])
        files = verify.read_product()
        files['demo.html'] += b'\n'
        with patch.object(verify, 'read_product', return_value=files):
            self.assertNotEqual(baseline, self.report('changed')['baseline_sha256'])
        self.assertFalse(list(self.folder.glob('.a23-report-*')))

    def test_failed_preflight_reports_sanitized_partial_baseline_and_blocks_suite(self):
        with patch.object(verify, 'read_product', side_effect=verify.Invalid('private-test /home/private-test')):
            failed = self.report('source', failed=True)
        self.assertFalse(failed['baseline_complete'])
        self.assertEqual(failed['checks']['product']['status'], 'failed')
        self.assertEqual(failed['checks']['readme']['status'], 'not_run')
        with patch.object(verify, 'read_product', return_value={'README.md': b'private-test'}):
            mismatch = self.report('mismatch', failed=True)
        self.assertEqual(mismatch['checks']['readme']['status'], 'failed')
        self.assertEqual(mismatch['checks']['suite']['status'], 'not_run')
        self.run.assert_not_called()

    def test_report_does_not_pass_skips_errors_warnings_partial_or_duplicate_timings(self):
        secret = r'Traceback at C:\Users\private-test, OPENAI_API_KEY=private-test'
        fail = self.timings.replace('passed', 'failed', 1)
        skip = self.timings.replace('passed', 'skipped', 1)
        with patch.object(verify, 'read_product', return_value=verify.read_product()):
            for name, status, out, err in [
                    ('failed', 1, fail, f'FAIL: test_private-test\n{secret}'),
                    ('skipped', 0, skip, self.summary.replace('OK', 'OK (skipped=1)')),
                    ('warning', 0, self.timings, f'ResourceWarning: {secret}\n{self.summary}'),
                    ('missing', 0, '', self.summary),
                    ('duplicate', 0, self.timings * 2, self.summary)]:
                self.run.return_value = Mock(returncode=status, stdout=out, stderr=err)
                with self.subTest(case=name):
                    data = self.report(name, failed=True)
                    self.assertTrue(data['baseline_complete'])
                    self.assertEqual(data['checks']['suite']['status'], 'failed')
                    if name in ('failed', 'skipped'):
                        self.assertEqual(data['checks'][verify.OFFLINE_CASES[0]]['status'], name)
            self.run.side_effect = verify.subprocess.TimeoutExpired('private-test', 120,
                                                                  output=b'A23_CASE 0 passed 7000\r\n')
            checks = self.report('timeout', failed=True)['checks']
            self.assertIn('timeout', checks['suite']['reason'])
            self.assertEqual(checks[verify.OFFLINE_CASES[0]]['status'], 'passed')
            self.assertEqual(checks[verify.OFFLINE_CASES[1]]['status'], 'not_run')

    def test_report_never_clobbers_or_leaves_partial_files(self):
        target = self.folder / 'result.json'
        target.write_bytes(b'preserve me')
        for path in (target, self.folder / 'report.log', self.folder / 'aux.json', self.folder / 'x.local.json',
                     self.folder / 'missing' / 'a.json', self.folder / 'report:alt.json'):
            with self.subTest(path=path), self.assertRaises(verify.Invalid):
                verify.main(['--offline', '--report-json', str(path)])
        self.assertEqual(target.read_bytes(), b'preserve me')
        with patch.object(Path, 'resolve', return_value=self.folder / 'linked'), self.assertRaises(verify.Invalid):
            verify.main(['--offline', '--report-json', str(self.folder / 'aliased.json')])
        self.run.assert_not_called()
        new = self.folder / 'new.json'
        with patch.object(verify.os, 'fsync', side_effect=OSError('private-test')), self.assertRaises(verify.Invalid):
            verify.main(['--offline', '--report-json', str(new)])
        self.assertFalse(new.exists())
        with patch.object(verify.os, 'fsync', side_effect=lambda _: new.write_bytes(b'other writer')):
            with self.assertRaises(verify.Invalid):
                verify.main(['--offline', '--report-json', str(new)])
        self.assertEqual(new.read_bytes(), b'other writer')
        self.assertEqual(set(self.folder.iterdir()), {target, new})
