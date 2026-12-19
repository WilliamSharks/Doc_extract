"""Inspect the real NSIS archive and replay its compiled file operations on Linux."""
import errno
import json
import re
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

import build_installer as b
import verify as v


class DocumentationChecks(unittest.TestCase):
    def test_readme_guides_installer_users(self):
        readme = (v.SOURCE / 'README.md').read_text(encoding='utf-8').replace('`', '')
        intro, instructions = readme.split('\n## ', 1)
        first_section = instructions.split('\n## ', 1)[0]
        windows, portable = instructions.split('## Portable version for Windows', 1)
        self.assertEqual(intro.splitlines()[0], '# ' + v.TITLE)
        for section, terms in (
                (intro, ('runs locally', 'Excel', 'Word', 'PDF', 'structured data', 'batch', 'save', 'export')),
                (first_section, ('Double-click ' + b.INSTALLER.name, rf'%LOCALAPPDATA%\Programs\{v.TITLE}',
                                 'No administrator rights', 'avoid Program Files', 'desktop', 'Start menu',
                                 f'one **{v.TITLE}** shortcut')),
                (windows, ('Click the desktop or Start menu shortcut', 'When the service is ready',
                           'automatically opens http://127.0.0.1:8000/', 'Do not open demo.html with file://',
                           'Keep the console window open', 'Closing it stops the service', 'port 8000 is in use',
                           'close the program using it', 'Do not change the port', '.a23_token',
                           'A23_llm_config.local.json', 'A23_data.db', 'in the program folder next to ' + v.EXE,
                           'elsewhere in AppData', 'write them to .env', 'On first launch', 'model setup page',
                           'working configuration', 'opens the main screen directly', 'defaults to English',
                           'English and Chinese', 'Uninstalling also leaves your data')),
                (portable, (v.ZIP_NAME, 'double-click ' + v.EXE, 'runtime', 'extracted folder'))):
            for term in terms:
                with self.subTest(term=term):
                    self.assertIn(term, section)
        self.assertLess(readme.index(b.INSTALLER.name), readme.index(v.ZIP_NAME))
        self.assertRegex(first_section, r'first time.*SmartScreen.*unrecognized app.*Run anyway')

    def test_documentation_has_no_credentials_or_examples(self):
        # Also reject short example keys, assignments and literal authentication headers.
        example = re.compile(r'''(?ix)
            (?:\bsk-|\bgithub_pat_|\bgh[pousr]_)[\w-]+
            | \bbearer\s+[a-z0-9<][a-z0-9._/<>-]*
            | (?:api[_ -]?key|(?:a23_api_|access[_ -]?)?token|密钥|令牌)["'`]?\s*[:=：]\s*["'`]?[\w<.-]+
        ''')
        for path in (v.BASE.parent / 'README.md', v.SOURCE / 'README.md', v.SOURCE / 'ARCHITECTURE.md',
                     v.SOURCE / 'OPTIMIZATION_NOTES.md', v.SOURCE / 'learning_data/README.txt'):
            with self.subTest(document=path.name):
                data = path.read_bytes()
                self.assertTrue(v.SECRET.search(data) is None and example.search(data.decode('utf-8')) is None,
                                '文档含疑似凭据或示例值')

    def test_readmes_match(self):
        self.assertEqual((v.BASE.parent / 'README.md').read_bytes(), (v.SOURCE / 'README.md').read_bytes())

    def test_english_launcher_and_setup(self):
        self.assertEqual(v.TITLE, 'Smart Document Extraction')
        self.assertEqual(b.SCRIPT.name, v.TITLE + '.nsi')
        self.assertEqual(b.INSTALLER.name, v.TITLE + ' Setup.exe')
        self.assertEqual(b.UNINSTALLER, 'Uninstall.exe')
        script = b.SCRIPT.read_text(encoding='utf-8-sig')
        self.assertEqual(re.findall(r'!insertmacro MUI_LANGUAGE "(.*?)"', script), ['English'])
        for line in (f'!define PRODUCT "{v.TITLE}"', f'!define UNINSTALLER "{b.UNINSTALLER}"',
                     '!define APP "${PRODUCT}.exe"', 'Caption "${PRODUCT} Setup"',
                     'UninstallCaption "Uninstall ${PRODUCT}"', '!define MUI_FINISHPAGE_RUN_TEXT "Start ${PRODUCT}"'):
            self.assertIn(line, script.splitlines())
        launcher = v.BASE / 'launcher'
        self.assertRegex((launcher / 'launcher.go').read_text(), rf'\bproduct\s*=\s*"{v.TITLE}"')
        for path in (launcher / 'launcher.go', launcher / 'windows_amd64.go', b.SCRIPT):
            with self.subTest(path=path.name):
                self.assertNotRegex(path.read_text(encoding='utf-8'), r'[\u3400-\u9fff]')

    def test_repository_ignore_rules(self):
        ignored = {'.env', 'demo/.env.local', '.a23_token', 'demo/..a23_token.tmp', 'A23_llm_config.local.json',
                   'demo/.A23_llm_config.local.json.tmp', 'A23_data.db', 'A23_data.db-wal', 'demo/A23_data.db-shm',
                   'demo/A23_data.db-workers.lock', 'test_files/input', 'demo/test_files/.a23-temp/user.docx',
                   'demo/learning_data/targets/a', 'runtime/python.exe', b.INSTALLER.name,
                   v.ZIP_NAME, v.EXE, 'windows-pack/dist/' + b.INSTALLER.name, 'exports/runtime/python.exe',
                   'exports/' + b.INSTALLER.name,
                   'windows-pack/build/layout', 'windows-pack/cache/wheels/a', 'backend/__pycache__/module.pyc'}
        allowed = {'README.md', 'demo/README.md', '.env.example', 'demo/.env.example', 'learning_data/README.txt',
                   'demo/learning_data/README.txt', 'demo/backend/database.py', 'windows-pack/build_installer.py',
                   'windows-pack/installer/' + b.SCRIPT.name}
        with tempfile.TemporaryDirectory(prefix='a23-ignore-') as tmp:
            root = Path(tmp)
            subprocess.run(['git', 'init', '--quiet', '--template=', tmp], check=True)
            shutil.copyfile(v.BASE.parent / '.gitignore', root / '.gitignore')
            (root / 'demo').mkdir()
            shutil.copyfile(v.SOURCE / '.gitignore', root / 'demo/.gitignore')
            checked = subprocess.run(['git', '-c', 'core.excludesFile=/dev/null', 'check-ignore', '--no-index',
                                      '-z', '--stdin'], cwd=root, input='\0'.join(sorted(ignored | allowed)) + '\0',
                                     capture_output=True, encoding='utf-8', check=True)
            self.assertEqual(set(checked.stdout.split('\0')[:-1]), ignored)


class InstallerChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(prefix='a23-installer-test-')
        cls.addClassCleanup(scratch.cleanup)
        cls.area = Path(scratch.name)
        cls.source = v.read_product()
        cls.expected = b.installer_manifest()
        cls.extracted = cls.area / '解包' / v.TITLE
        b.check_archive(b.INSTALLER, cls.expected, cls.extracted)
        b.prepare_layout(cls.area, cls.expected[0], cls.expected[1])
        cls.rebuilt = cls.area / b.INSTALLER.name
        cls.uninstaller = b.compile_installer(cls.area, cls.rebuilt, '-V2')
        cls.script = subprocess.check_output(b.compiler_args(cls.area, cls.area / 'unused.exe', '-PPO'),
                                             encoding='utf-8')
        cls.install = cls.section(v.TITLE)
        cls.remove = cls.section('Uninstall')

    @classmethod
    def section(cls, name):
        body = cls.script.split(f'Section "{name}"\n', 1)[1].split('\nSectionEnd', 1)[0]
        return [line.partition(' ;')[0].strip() for line in body.splitlines()]

    def test_independent_rebuild_matches_release(self):
        self.assertEqual(b.sha_file(self.rebuilt), b.sha_file(b.INSTALLER))

    def test_installer_matches_portable_product_files(self):
        changed = {name for name in v.PRODUCT_FILES
                   if (self.extracted / name).read_bytes() != (b.PAYLOAD / name).read_bytes()}
        self.assertEqual(changed, set())
        self.assertEqual((self.extracted / 'README.md').read_bytes(), self.source['README.md'])

    def test_changed_zip_comment_invalidates_frozen_release(self):
        archive = self.area / b.PORTABLE_ZIP.name
        shutil.copyfile(b.PORTABLE_ZIP, archive)
        with zipfile.ZipFile(archive, 'a') as changed:
            changed.comment += b'changed'
        with self.assertRaisesRegex(v.Invalid, '冻结'):
            v.audit(b.PAYLOAD, archive, require_frozen=True)

    def test_corrupt_uninstaller_is_rejected(self):
        damaged = self.area / 'damaged.exe'
        shutil.copyfile(self.uninstaller, damaged)
        with damaged.open('r+b') as binary:
            binary.seek(-1, 2)
            last = binary.read(1)[0]
            binary.seek(-1, 2)
            binary.write(bytes([last ^ 1]))
        with self.assertRaisesRegex(v.Invalid, 'CRC'):
            b.check_nsis_pe(damaged)

    def test_compiled_ui_permissions_and_shortcuts(self):
        self.assertEqual(b.INSTALLER.name, v.TITLE + ' Setup.exe')
        registry = rf'Software\Microsoft\Windows\CurrentVersion\Uninstall\{v.TITLE}'
        for line in ('Unicode true', 'Target amd64-unicode', 'RequestExecutionLevel user',
                     'SetCompressor /SOLID zlib', f'Name "{v.TITLE}"', f'Caption "{v.TITLE} Setup"',
                     f'UninstallCaption "Uninstall {v.TITLE}"',
                     rf'InstallDir "$LOCALAPPDATA\Programs\{v.TITLE}"',
                     f'InstallDirRegKey HKCU "{registry}" "InstallLocation"', 'SetShellVarContext current',
                     f'WriteRegStr HKCU "{registry}" "DisplayName" "{v.TITLE}"',
                     f'DeleteRegKey HKCU "{registry}"', 'PageEx directory', 'PageEx un.uninstConfirm'):
            self.assertIn(line, self.script.splitlines())
        self.assertNotRegex(self.script, r'(?im)^\s*(?:WriteReg\w+|DeleteReg\w+)\s+HKLM\b')
        self.assertNotIn('SetShellVarContext all', self.script)
        self.assertIn(rf"""WriteRegStr HKCU "{registry}" "UninstallString" '$\"$INSTDIR\{b.UNINSTALLER}$\"'""",
                      self.install)
        # UI2 emits BM_SETCHECK / BST_CHECKED for this control and reads its state on Finish.
        for line in ('SendMessage $mui.FinishPage.Run 0x00F1 1 0',
                     'SendMessage $mui.FinishPage.Run 0x00F0 0 0 $mui.FinishPage.ReturnValue',
                     rf'Exec "$\"$INSTDIR\{v.EXE}$\""'):
            self.assertIn(line, self.script.splitlines())
        expected = [rf'CreateShortcut "{folder}\{v.TITLE}.lnk" "$INSTDIR\{v.EXE}"'
                    for folder in ('$DESKTOP', '$SMPROGRAMS')]
        self.assertEqual([op for op in self.script.splitlines() if op.lower().startswith('createshortcut ')], expected)
        for shortcut in expected:
            before = self.install[:self.install.index(shortcut)]
            self.assertEqual([op for op in before if op.startswith('SetOutPath ')][-1], 'SetOutPath "$INSTDIR"')

    def test_directory_guards_apply_before_file_writes(self):
        check = self.script.split('Function CheckDestination\n', 1)[1].split('FunctionEnd', 1)[0]
        for root in ('$PROGRAMFILES64', '$PROGRAMFILES32', r'C:\Program Files', r'C:\Program Files (x86)', '$WINDIR'):
            self.assertIn(f'PathIsPrefixW(w "{root}", w r0)', check)
        for instruction in ('GetFullPathNameW', 'GetFinalPathNameByHandleW', 'CreateDirectory "$INSTDIR"',
                            'GetTempFileName $0 "$INSTDIR"', 'FileOpen $1 "$0" w', 'FileWriteByte $1 65',
                            'FileClose $1', 'Delete "$0"', 'Cannot write to the selected folder', 'Goto protected'):
            self.assertIn(instruction, check)
        callback = re.search(r'^PageCallbacks \S+ \S+ (mui\.DirectoryLeave_\S+)$', self.script, re.M)
        self.assertIsNotNone(callback)
        self.assertIn(f'Function "{callback.group(1)}"\nCall "CheckDestination"', self.script)
        self.assertLess(self.install.index('Call CheckDestination'), self.install.index('SetOverwrite on'))
        self.assertLess(self.install.index('SetOverwrite on'), self.install.index('SetOutPath "$INSTDIR"'))
        self.assertIn('Your data and other files remain in this folder', ' '.join(self.remove))

    def test_shared_exclusions_reject_before_opening(self):
        def do_not_read():
            self.fail('校验器打开了违禁路径')
        for name in ('runtime/backup-wal', 'runtime/backup-shm', 'runtime/QA-report.md',
                     'runtime/cache/wheel', 'runtime/build/intermediate', 'runtime/dist/cache.dat',
                     'learning_data/originals/x', 'learning_data/samples/x', 'learning_data/targets/x'):
            with self.subTest(name=name), self.assertRaises(v.Invalid):
                v.inspect([(name, False, do_not_read)], self.source)

    def test_clean_install_upgrade_and_uninstall(self):
        home = self.area / '用户 张三'
        root = home / '我的 程序' / v.TITLE
        locations = {'$INSTDIR': root, '$DESKTOP': home / '桌面', '$SMPROGRAMS': home / '开始菜单',
                     '$TEMP': self.area / '临时'}
        for folder in locations.values():
            folder.mkdir(parents=True)

        def destination(path):
            folder, *relative = path.split('\\')
            if relative:
                v.safe_name('/'.join(relative))  # no wildcard, traversal, device name or alternate stream
            return locations[folder].joinpath(*relative)

        def copy_program():
            out = None
            for line in self.install:
                op = line.partition(' ')[0]
                args = re.findall(r'"([^"]+)"', line)
                if op == 'SetOutPath':
                    out = destination(args[0])
                    out.mkdir(parents=True, exist_ok=True)
                elif op == 'File':
                    relative = Path(args[0]).relative_to(self.area / v.TITLE)
                    self.assertEqual(out / relative.name, root / relative)
                    shutil.copyfile(self.extracted / relative, out / relative.name)
                elif op == 'WriteUninstaller':
                    shutil.copyfile(self.uninstaller, destination(args[0]))
                elif op == 'CreateShortcut':
                    # Represent the shell link's target and working directory in the fixture.
                    destination(args[0]).write_text(json.dumps([str(destination(args[1])), str(out)]))
                else:
                    self.assertNotIn(op, ('CopyFiles', 'Rename', 'Delete', 'RMDir', 'FileOpen'))

        def remove_program():
            for line in self.remove:
                op = line.partition(' ')[0]
                if op not in ('Delete', 'RMDir'):
                    self.assertNotIn(op, ('CopyFiles', 'Rename', 'File', 'FileOpen'))
                    continue
                # Only literal Delete and non-recursive RMDir are accepted here.
                path = destination(re.fullmatch(op + r' "([^"]+)"', line).group(1))
                if op == 'Delete':
                    path.unlink(missing_ok=True)
                elif path.exists():
                    try:
                        path.rmdir()
                    except OSError as error:
                        if error.errno != errno.ENOTEMPTY:
                            raise

        copy_program()
        self.assertEqual((root / 'README.md').read_bytes(), (v.SOURCE / 'README.md').read_bytes())
        entries = list(v.directory_entries(root))
        for name, _, _ in entries:
            v.check_path(name)  # includes the installer-generated uninstaller
        self.assertEqual(b.sha_file(root / b.UNINSTALLER), b.sha_file(self.uninstaller))
        self.assertEqual(v.inspect((entry for entry in entries if entry[0] != b.UNINSTALLER), self.source),
                         self.expected)
        link = v.TITLE + '.lnk'
        for folder in (locations['$DESKTOP'], locations['$SMPROGRAMS']):
            self.assertEqual([p.name for p in folder.iterdir()], [link])
            self.assertEqual(json.loads((folder / link).read_text()), [str(root / v.EXE), str(root)])

        fixtures = ['.a23_token', '..a23_token.swap', '.a23_token.lock', 'A23_llm_config.local.json',
                    '.A23_llm_config.local.json.tmp', 'A23_llm_config.local.json.lock', 'A23_data.db',
                    'A23_data.db-wal', 'A23_data.db-shm', 'A23_data.db-workers.lock', 'test_files/历史 文件.txt',
                    'test_files/.a23-temp/user.docx', 'learning_data/originals/a',
                    'learning_data/samples/b', 'learning_data/targets/c', 'backend/我的笔记.txt',
                    'runtime/Lib/site-packages/用户文件.txt']
        for name in fixtures:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            data = ('offline fixture ' + name).encode()
            if name == 'A23_llm_config.local.json':
                data = b'{"model": "offline-fixture"}'
            path.write_bytes(data)
        def snapshot():
            return {name: ((root / name).read_bytes(), b.sha_file(root / name)) for name in fixtures}

        initial = snapshot()
        for name in (v.EXE, 'runtime/python.exe', 'main.py'):
            (root / name).write_bytes(b'previous program version')
        copy_program()
        self.assertEqual(snapshot(), initial)
        for name, expected_hash in self.expected[0].items():
            self.assertEqual(b.sha_file(root / name), expected_hash, name)
        remove_program()
        self.assertEqual(snapshot(), initial)
        self.assertEqual({p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()}, set(fixtures))
        for folder in (locations['$DESKTOP'], locations['$SMPROGRAMS']):
            self.assertEqual(list(folder.iterdir()), [])
        print(f'模拟安装违禁项 0；升级与卸载均保留 {len(fixtures)} 个用户文件的完整内容与 SHA-256。')


if __name__ == '__main__':
    unittest.main()
