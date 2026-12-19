"""Exercise release gates with temporary inputs only. No Windows process is run."""
import base64
import hashlib
import io
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
import warnings
import zipfile
from email.message import Message
from pathlib import Path

import build
import verify as v


class ReleaseChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='a23-package-test-')
        self.addCleanup(self.tmp.cleanup)
        self.area = Path(self.tmp.name)

    def test_product_allowlist(self):
        files = v.read_product()
        self.assertEqual(set(files), set(v.PRODUCT_FILES))
        self.assertEqual({p for p in files if p.startswith('learning_data/')}, {'learning_data/README.txt'})
        self.assertEqual({p for p in files if p.startswith('backend/')},
                         {p.relative_to(v.SOURCE).as_posix() for p in (v.SOURCE/'backend').rglob('*.py')})
        for name, modified in (('.env.example', b'VARIABLE=filled\n'), ('.gitignore', b'*.db\n'),
                               ('README.md', b'# wrong title\n'), ('demo.html', b'<title>legacy</title>'),
                               ('learning_data/README.txt', '中文说明'.encode())):
            with self.subTest(name=name), self.assertRaises(v.Invalid):
                v.product_checks(dict(files, **{name: modified}))

    def test_reject_forbidden_names_before_open(self):
        def must_not_read():
            self.fail('forbidden path was opened')
        for name in ('.env', 'backend/.env.backup', 'A23_data.db-wal', '.a23_token.lock', '..a23_token.tmp',
                     '.A23_llm_config.local.json.1', 'A23_llm_config.local.json.lock', 'a.sqlite3',
                     'runtime/__pycache__/a.pyc', 'runtime/data.pyo', 'debug_logs/info.log', 'test_files/input',
                     'tests/test_app.py', 'tools/run.py', 'batch_summaries/x', 'learning_data/targets/a',
                     'runtime/Lib/site-packages/tmp_raw_llm.txt', 'runtime/Lib/site-packages/.a23-temp/input',
                     '.venv/bin/python', 'runtime/.git/config', 'runtime/a.so.1', 'qa-a23/result.md',
                     'windows-pack/launcher/main.go', 'runtime/pip.ini', 'runtime/private.ini', 'backend/extra.py',
                     'runtime/Lib/site-packages/tools/dev.py'):
            with self.subTest(name=name), self.assertRaises(v.Invalid):
                v.inspect([(name, False, must_not_read)], {})

    def test_real_launcher_pe_and_wrong_subsystem(self):
        data = (build.WORK/v.EXE).read_bytes()
        v.check_pe(data, v.EXE, console=True)
        pe = int.from_bytes(data[60:64],'little')
        for offset, value in ((pe+4,b'\x4c\x01'), (pe+24,b'\x0b\x01'), (pe+24+68,b'\x02\x00')):
            with self.subTest(offset=offset), self.assertRaises(v.Invalid):
                v.check_pe(data[:offset]+value+data[offset+2:], v.EXE, console=True)
        with self.assertRaisesRegex(v.Invalid, 'ELF'):
            v.inspect([('runtime/python312.dll', False, lambda:b'\x7fELF')], {})

    def test_both_views_reject_partial_distribution(self):
        source = v.read_product()
        root = self.area/v.TITLE
        root.mkdir()
        for name, data in source.items():
            path = root/name
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(data)
        (root/v.EXE).write_bytes((build.WORK/v.EXE).read_bytes())
        archive = self.area/v.ZIP_NAME
        build.archive_tree(root, archive)
        with self.assertRaisesRegex(v.Invalid, r'目录校验失败.*runtime/python.exe.*ZIP校验失败.*runtime/python.exe'):
            v.audit(root, archive)

    def test_clean_zip_product_starts_in_temporary_root(self):
        root = self.area/'张 三'/v.TITLE
        root.mkdir(parents=True)
        with zipfile.ZipFile(v.BASE/'dist'/v.ZIP_NAME) as archive:
            for name in v.PRODUCT_FILES:
                path = root/name
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_bytes(archive.read(v.TITLE+'/'+name))
        qa = v.BASE.parent/'qa-a23/venv/bin/python'
        if not qa.is_file():
            qa = sys.executable
        env = dict(PATH=os.defpath, TMPDIR=self.tmp.name, PYTHON_DOTENV_DISABLED='1', LC_ALL='C.UTF-8')
        code = '''
            import importlib.util, os, secrets, sys
            from pathlib import Path
            from unittest.mock import patch
            from fastapi.testclient import TestClient
            root = Path.cwd()
            sys.path.insert(0, str(root))
            with patch('socket.socket.connect', side_effect=AssertionError('offline only')):
                import main
                from backend.api_security import LOCAL_SESSION_PATH
                from backend.local_config import PROJECT_ROOT
                assert PROJECT_ROOT == root
                options = dict(base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50101),
                               backend_options={'use_uvloop': bool(importlib.util.find_spec('uvloop'))})
                with TestClient(main.app, **options) as browser:
                    health = browser.get('/health').json()
                    assert (health['module'], health['status']) == ('unified', 'healthy')
                    page = browser.get('/').text
                    assert '<html lang="en">' in page and f'<title>{sys.argv[1]}</title>' in page
                    assert '<option value="zh"' in page
                    assert browser.get(LOCAL_SESSION_PATH).json() == {'session_established':True, 'model_ready':False}
                    assert (root/'A23_data.db').is_file() and (root/'.a23_token').is_file()
                    assert not (root/'A23_llm_config.local.json').exists()
                    config = dict(provider_type='cloud', provider='kimi', base_url='https://api.moonshot.cn/v1',
                                  model='offline', api_key=secrets.token_urlsafe(32))
                    assert browser.post('/llm/config/save',json=config).json()['model_ready']
                with TestClient(main.app, **options) as fresh:
                    assert fresh.get(LOCAL_SESSION_PATH).json()['model_ready']
                    assert fresh.get('/docs').status_code != 200
                assert (root/'A23_llm_config.local.json').is_file() and not (root/'.env').exists()
                from backend.database import engine
                engine.dispose()
        '''
        result = subprocess.run([str(qa),'-I','-B','-c',textwrap.dedent(code),v.TITLE], cwd=root,env=env,
                                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=45)
        self.assertEqual(result.returncode,0,'ZIP 产品源码的隔离首启或本机会话验证失败')

    def test_zip_rejects_unsafe_entries(self):
        for name, mode in [(v.TITLE+'/../x', stat.S_IFREG), (v.TITLE+'/C:bad', stat.S_IFREG),
                           (v.TITLE+'/NUL.txt', stat.S_IFREG), (v.TITLE+'/runtime/link',stat.S_IFLNK),
                           ('other/file',stat.S_IFREG), (v.TITLE+'/runtime/a.dll',stat.S_IFREG)]:
            with self.subTest(name=name):
                stream = io.BytesIO()
                with zipfile.ZipFile(stream,'w') as archive:
                    archive.writestr(build.zip_entry(v.TITLE, True), b'')
                    info = zipfile.ZipInfo(name)
                    info.external_attr = mode << 16
                    archive.writestr(info,b'')
                with zipfile.ZipFile(stream) as archive, self.assertRaises(v.Invalid):
                    v.inspect(v.archive_entries(archive), {})
        with self.assertRaises(v.Invalid):
            list(v.directory_entries(self.area))
        stream = io.BytesIO()
        with zipfile.ZipFile(stream,'w') as archive, warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            archive.writestr(build.zip_entry(v.TITLE, True),b'')
            archive.writestr(build.zip_entry(v.TITLE, True),b'')
        with zipfile.ZipFile(stream) as archive, self.assertRaisesRegex(v.Invalid, '重复'):
            list(v.archive_entries(archive))

    def test_exact_source_stdlib_projection(self):
        names = ['encodings/__init__.py','asyncio/__init__.py','sqlite3/__init__.py','json/__init__.py']
        original = io.BytesIO()
        with zipfile.ZipFile(original,'w') as archive:
            for name in names + ['test/fixture.py']:
                archive.writestr(name+'c', b'fixture bytecode')
        source, out = self.area/'fixture.tar.xz', self.area/'stdlib.zip'
        with tarfile.open(source, 'w:xz') as tar:
            for name in names:
                body = ('# '+name+'\n').encode()
                info = tarfile.TarInfo(f'Python-{v.VERSION}/Lib/'+name)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        build.stdlib_from_source(original, source, out)
        with zipfile.ZipFile(out) as archive:
            self.assertEqual(set(archive.namelist()), set(names))
            self.assertEqual(archive.read(names[0]), ('# '+names[0]+'\n').encode())

    def test_windows_dependency_markers_and_tags(self):
        packages = {'httptools','watchfiles','websockets','pyyaml','colorama','tzdata'}
        meta, wheels = {}, {}
        for name in packages | {'uvicorn'}:
            msg, wheel = Message(), Message()
            msg['Name'], msg['Version'] = name, '1.0'
            wheel['Tag'] = 'cp312-cp312-win_amd64' if name == 'httptools' else 'py3-none-any'
            meta[name], wheels[name] = msg, wheel
        for name in packages:
            meta['uvicorn']['Requires-Dist'] = name+'; sys_platform == "win32" and extra == "standard"'
        meta['uvicorn']['Requires-Dist'] = 'uvloop; sys_platform != "win32" and extra == "standard"'
        req = b'uvicorn[standard]==1.0\n'
        self.assertEqual(v.verify_dependencies(meta,wheels,req),7)
        wheels['httptools'].replace_header('Tag','cp312-cp312-manylinux_2_17_x86_64')
        with self.assertRaisesRegex(v.Invalid, '标签'):
            v.verify_dependencies(meta,wheels,req)
        del meta['httptools'], wheels['httptools']
        with self.assertRaisesRegex(v.Invalid, '缺少 Windows 依赖'):
            v.verify_dependencies(meta,wheels,req)

    def test_wheel_record_rejects_extra_or_changed_file(self):
        path = 'demo_module.py'
        directory = v.SITE+'demo-1.dist-info'
        data = b'# fixture\n'
        sha = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')
        record = f'{path},sha256={sha},{len(data)}\ndemo-1.dist-info/RECORD,,\n'.encode()
        hashes = {v.SITE+path:v.digest(data), directory+'/RECORD':v.digest(record)}
        v.check_records({directory:record},hashes)
        with self.assertRaisesRegex(v.Invalid,'未登记'):
            v.check_records({directory:record}, dict(hashes, **{v.SITE+'unexpected':v.digest(b'')}))
        hashes[v.SITE+path] = v.digest(b'changed')
        with self.assertRaisesRegex(v.Invalid,'摘要'):
            v.check_records({directory:record},hashes)


if __name__ == '__main__':
    unittest.main()
