"""Source-only Windows release checks. Never import the builder or open dist/."""
import importlib.util
from pathlib import Path
import re
import unittest
from unittest.mock import patch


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

    def test_manifest_rejects_omissions_and_duplicate_paths(self):
        files = verify.PRODUCT_FILES
        for bad in (tuple(name for name in files if name != 'backend/storage_cleanup.py'),
                    tuple(name for name in files if name != 'backend/model_limits.py'),
                    tuple(name for name in files if name != 'backend/model_usage.py'),
                    tuple(name for name in files if name != 'backend/usage_reports.py'),
                    tuple(name for name in files if name != 'backend/database_maintenance.py'),
                    tuple(name for name in files if name != 'backend/result_revisions.py'),
                    tuple(name for name in files if name != 'backend/result_exports.py'),
                    tuple(name for name in files if name != 'backend/revision_history.py'),
                    tuple(name for name in files if name != 'backend/revision_diffs.py'),
                    tuple(name for name in files if name != 'backend/revision_merge.py'),
                    tuple(name for name in files if name != 'backend/result_pages.py'),
                    tuple(name for name in files if name != 'backend/editor_settings.py'),
                    tuple(name for name in files if name != 'backend/result_quality.py'),
                    tuple(name for name in files if name != 'backend/quality_rules.py'),
                    tuple(name for name in files if name != 'backend/revision_windows.py'),
                    tuple(name for name in files if name != 'backend/batch_duplicates.py'),
                    tuple(name for name in files if name != 'backend/duplicate_review.py'),
                    tuple(name for name in files if name != 'backend/quality_index.py'),
                    tuple(name for name in files if name != 'backend/editor_html.py'),
                    files + ('main.py',), files + ('MAIN.py',)):
            with self.subTest(size=len(bad)), patch.object(verify, 'PRODUCT_FILES', bad):
                with self.assertRaises(verify.Invalid):
                    verify.read_product()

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

    def test_runtime_pins_reject_duplicates_missing_names_and_bad_hashes(self):
        pins = (PACK / 'runtime-win312.sha256').read_text(encoding='ascii')
        for name in ('python.exe', '_asyncio.pyd', '_overlapped.pyd', '_queue.pyd'):
            line = next(line for line in pins.splitlines() if line.endswith('  ' + name))
            for bad in ('', line[1:], line + '\n' + line.replace(name, name.upper())):
                changed = pins.replace(line + '\n', bad + '\n' if bad else '')
                with self.subTest(name=name, line=bad), patch.object(Path, 'read_text', return_value=changed):
                    with self.assertRaises(verify.Invalid):
                        verify.original_runtime()

    def test_docs_agree_with_source_and_windows_entry_points(self):
        readme = self.files['README.md']
        self.assertEqual(readme, (PACK.parent / 'README.md').read_bytes())
        for setting in (b'A23_MAX_CONCURRENT_TASKS', b'A23_TASK_TIMEOUT_SECONDS', b'A23_BATCH_HISTORY_LIMIT',
                        b'A23_MODEL_MAX_CONCURRENCY', b'A23_MODEL_MIN_INTERVAL_MS', b'A23_MODEL_MAX_RETRIES',
                        b'A23_DAILY_REQUEST_BUDGET', b'A23_DAILY_TOKEN_BUDGET',
                        b'A23_BUDGET_WARNING_PERCENT', b'A23_USAGE_RETENTION_DAYS', b'A23_SQLITE_TIMEOUT',
                        b'A23_REVISION_MAX_CHANGES', b'A23_REVISION_HISTORY_LIMIT',
                        b'A23_RESULT_PAGE_SIZE', b'A23_QUALITY_PAGE_SIZE',
                        b'A23_QUALITY_CACHE_MIB', b'A23_MAX_JSON_BYTES',
                        b'A23_DUPLICATE_EXPORT_MAX_ROWS',
                        b'A23_DRAFT_RETENTION_DAYS', b'A23_DRAFT_CAPACITY_KIB',
                        b'A23_STORAGE_RETENTION_DAYS', b'A23_TEMP_RETENTION_HOURS'):
            self.assertIn(setting + b'=', self.files['.env.example'].splitlines())
            self.assertIn(setting, readme)
            self.assertIn(setting, self.files['ARCHITECTURE.md'])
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
