"""Round-trip and fail-closed checks for the offline archive transport."""
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from tests.isolated_runtime import TEST_ROOT, offline_network
from backend import snapshot_archive as archive


class SnapshotArchiveTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.input = self.root / '业务记录 #1.txt'
        self.input.write_bytes(b'original')
        self.path = self.root / '备份.zip'
        self.restored = self.root / '恢复'
        self.name = 'test_files/' + self.input.name
        self.files = {self.name: self.input}

    def build(self):
        return archive.create_archive(self.path, self.files, {'layout': 1})

    def reject(self):
        check = Mock()
        with self.assertRaises(archive.InvalidSnapshot):
            archive.restore_archive(self.path, self.restored, check)
        check.assert_not_called()
        self.assertEqual(set(self.root.iterdir()), {self.input, self.path})

    def rewrite(self, files, manifest):
        with ZipFile(self.path, 'w') as bundle:
            for name, content in files:
                bundle.writestr(name, content)
            bundle.writestr('manifest.json', manifest)

    def test_new_zip_and_new_directory_round_trip_with_independent_digests(self):
        empty = self.root / 'empty'
        empty.touch()
        self.files['learning_data/empty'] = empty
        self.input.write_bytes(('采购合同/#104\n' * 100).encode())
        with patch.object(archive, '_CHUNK', 19):
            expected = self.build()
            validated = Mock()
            manifest = archive.restore_archive(self.path, self.restored, validated)
        self.assertEqual(manifest, expected)
        validated.assert_called_once()
        self.assertEqual(validated.call_args.args[1], {'layout': 1})
        self.assertEqual(manifest['format'], 'a23-snapshot')
        self.assertEqual(manifest['version'], 1)
        self.assertRegex(manifest['created_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertEqual(len(manifest['files']), 2)
        with ZipFile(self.path) as bundle:
            self.assertEqual(set(bundle.namelist()), {'manifest.json', *self.files})
            self.assertEqual(json.loads(bundle.read('manifest.json')), manifest)
        digest = manifest.pop('manifest_sha256')
        raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
        for row in manifest['files']:
            raw = (self.restored / row['path']).read_bytes()
            self.assertEqual(raw, self.files[row['path']].read_bytes())
            self.assertEqual(len(raw), row['size'])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), row['sha256'])

    def test_verify_all_bytes_before_extraction_even_with_rebuilt_zip_crc(self):
        manifest = self.build()
        self.rewrite([(self.name, b'modified')], json.dumps(manifest))
        # Rebuilding the ZIP repairs its CRC, but not the SHA-256.
        with patch.object(archive, '_verify', wraps=archive._verify) as verify:
            self.reject()
            self.assertEqual(verify.call_count, 1)
        manifest['metadata']['layout'] = 2
        self.rewrite([(self.name, b'original')], json.dumps(manifest))
        self.reject()

    def test_preflight_checks_every_member_and_never_allocates_a_stage(self):
        expected = self.build()
        stamp = self.path.stat().st_mtime_ns
        with patch.object(archive.tempfile, 'TemporaryDirectory', side_effect=AssertionError('stage created')), \
                patch.object(archive.shutil, 'disk_usage', return_value=Mock(free=0)) as probe:
            with archive.verified_restore(self.path, self.restored) as (bundle, manifest, space):
                self.assertEqual(manifest, expected)
                self.assertEqual(bundle.read(self.name), b'original')
                self.assertEqual(space['payload_bytes'], 8)
                self.assertFalse(space['enough_space'])
                self.assertEqual(space['free_bytes'], 0)
            self.assertEqual(stamp, self.path.stat().st_mtime_ns)
            probe.assert_called_once_with(self.root)
            self.rewrite([(self.name, b'modified')], json.dumps(expected))
            with self.assertRaises(archive.InvalidSnapshot), archive.verified_restore(self.path, self.restored):
                self.fail('corrupt member with a new CRC passed the dry run')
            self.rewrite([('../outside.txt', b'original')], json.dumps(expected))
            with self.assertRaises(archive.InvalidSnapshot), archive.verified_restore(self.path, self.restored):
                self.fail('unsafe path passed the dry run')
            probe.assert_called_once()
        self.assertEqual(set(self.root.iterdir()), {self.input, self.path})

    def test_actual_restore_rechecks_free_space_before_staging_and_allows_exact_fit(self):
        self.input.write_bytes(bytes(4097))
        self.files['second'] = self.input
        manifest = self.build()
        required = (1 << 20) + 4 * 4096
        before = set(self.root.iterdir())
        prepare = Mock()
        with patch.object(archive.shutil, 'disk_usage', return_value=Mock(free=required)) as probe:
            with archive.verified_restore(self.path, self.restored) as (_, _, space):
                self.assertEqual(space, dict(free_bytes=required, payload_bytes=8194, required_bytes=required,
                                             enough_space=True))
            with patch.object(archive.tempfile, 'TemporaryDirectory', side_effect=AssertionError('stage created')):
                probe.return_value.free -= 1
                with self.assertRaises(archive.InsufficientSpace) as error:
                    archive.restore_archive(self.path, self.restored, prepare)
                self.assertEqual(error.exception.errno, errno.ENOSPC)
                self.assertEqual((error.exception.required, error.exception.free), (required, required - 1))
                with patch.object(archive.shutil, 'disk_usage', side_effect=PermissionError('unavailable')), \
                        self.assertRaises(PermissionError):
                    archive.restore_archive(self.path, self.restored, prepare)
                self.assertEqual(set(self.root.iterdir()), before)
                prepare.assert_not_called()
            probe.return_value.free += 1
            self.assertEqual(archive.restore_archive(self.path, self.restored, prepare), manifest)
            prepare.assert_called_once()
            self.assertEqual(probe.call_count, 3)
            self.assertEqual((self.restored / 'second').read_bytes(), self.input.read_bytes())

    def test_duplicate_ambiguous_and_unlisted_entries_are_rejected(self):
        manifest = self.build()
        raw = json.dumps(manifest)
        self.rewrite([('other', b'original')], raw)
        self.reject()
        self.rewrite([(self.name, b'original'), ('extra', b'x')], raw)
        self.reject()
        self.rewrite([(self.name, b'original')], '{"version":1,' + raw[1:])
        self.reject()
        self.rewrite([(self.name, b'original')], '{"version":' + '[' * 1500 + '0' + ']' * 1500 + '}')
        self.reject()
        for names in (('A', 'a'), ('A', 'Ａ'), ('café', 'cafe\u0301'), ('A', 'A/sub'),
                      ('A/sub', 'A'), ('A/one', 'a/two'), ('MANIFEST.JSON', 'other')):
            with self.subTest(names=names):
                with self.assertRaises(archive.InvalidSnapshot):
                    archive.create_archive(self.root / 'bad.zip', dict.fromkeys(names, self.input), {})
                self.rewrite([(name, b'original') for name in names], raw)
                self.reject()

    def test_traversal_devices_streams_hidden_names_and_path_aliases(self):
        names = ('../../escape', '/absolute', 'C:/input', 'C:input', '//server/share', 'a//b',
                 'a/./b', 'a/../b', 'a/．．/b', 'a/..／b', 'a/e:stream', 'path./file',
                 'folder /file', 'AUX.txt', 'PrN .txt', 'LPT9.log', 'COM¹.txt', 'CONOUT$',
                 'folder/<bad>', 'bad\u0001.txt', 'doc\u202exlsx', 'trailing.', 'x ', 'nested/.env',
                 '.a23_token', 'A23_llm_config.local.JSON', 'a' * 256, 'x/' * 12 + 'file')
        for name in names:
            with self.subTest(name=name):
                with self.assertRaises(archive.InvalidSnapshot):
                    archive.create_archive(self.root / 'bad.zip', {name: self.input}, {})
                records = [dict(path=name, size=8, sha256=hashlib.sha256(b'original').hexdigest())]
                raw = json.dumps(archive._manifest(records, {}))
                self.rewrite([(name, b'original')], raw)
                self.reject()
        # Write raw bytes because ZipInfo normalizes backslashes on Windows
        # and may silently truncate at embedded NUL on all platforms.
        for unsafe in (b'..\\bad', b'a\x00file'):
            self.rewrite([('abcdef', b'original')], '{}')
            self.path.write_bytes(self.path.read_bytes().replace(b'abcdef', unsafe))
            self.reject()

    def test_external_member_attributes_cannot_create_links_devices_or_directories(self):
        manifest = self.build()
        for attribute in (stat.S_IFLNK << 16, stat.S_IFDIR << 16, stat.S_IFIFO << 16, stat.S_IFCHR << 16,
                          stat.FILE_ATTRIBUTE_REPARSE_POINT, stat.FILE_ATTRIBUTE_DIRECTORY):
            with self.subTest(attribute=attribute):
                entry = ZipInfo(self.name)
                entry.external_attr = attribute
                self.rewrite([(entry, b'original')], json.dumps(manifest))
                self.reject()

    def test_no_decompression_or_unbounded_central_directory_read(self):
        manifest = self.build()
        original = self.path.read_bytes()
        with ZipFile(self.path, 'w', compression=ZIP_DEFLATED) as bundle:
            bundle.writestr(self.name, b'0' * 1_000_000)
            bundle.writestr('manifest.json', json.dumps(manifest))
        self.reject()
        for damaged in (original + b'junk', original[:-1], original[:-10] + b'\xff' * 4 + original[-6:],
                        original[:-18] + b'\x01' + original[-17:],
                        original[:-42] + b'PK\x06\x07' + original[-38:]):
            self.path.write_bytes(damaged)
            with patch.object(archive, 'ZipFile') as opened:
                self.reject()
                opened.assert_not_called()
        self.path.write_bytes(original)
        for limit, value in (('MAX_BYTES', len(original)-1), ('MAX_FILES', 0), ('MAX_MANIFEST', 16)):
            with self.subTest(limit=limit), patch.object(archive, limit, value):
                self.reject()
                with self.assertRaises(archive.InvalidSnapshot):
                    archive.create_archive(self.root / 'limit.zip', self.files, {'layout': 1})
                self.assertFalse((self.root / 'limit.zip').exists())

    def test_local_link_inputs_and_reparse_parents_are_rejected(self):
        linked = self.root / 'alias.txt'
        original = Path.lstat

        def hardlink(path):
            if path == self.input:
                return Mock(st_file_attributes=0, st_nlink=2, st_mode=stat.S_IFREG)
            return original(path)

        # Some Windows sandboxes forbid creating local links. Exercise the
        # same lstat evidence without depending on machine-wide privileges.
        with patch.object(Path, 'lstat', hardlink), self.assertRaises(archive.InvalidSnapshot):
            archive.create_archive(self.path, self.files, {})
        self.build()

        def reparse(path):
            info = original(path)
            if path == self.root:
                return Mock(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT, st_mode=info.st_mode)
            return info

        with patch.object(Path, 'lstat', reparse):
            with self.assertRaises(archive.InvalidSnapshot):
                archive.checked_path(self.input)
            with self.assertRaises(archive.InvalidSnapshot):
                archive.restore_archive(self.path, self.restored, Mock())
        self.assertFalse(self.restored.exists())
        if os.name != 'nt':
            linked.symlink_to(self.root, target_is_directory=True)
            with self.assertRaises(archive.InvalidSnapshot):
                archive.checked_path(linked / self.input.name)
            with self.assertRaises(archive.InvalidSnapshot):
                archive.restore_archive(self.path, linked / 'bad', Mock())

    def test_failed_backup_restore_or_interruption_never_publishes_partial_data(self):
        for error in (OSError(errno.ENOSPC, 'full'), PermissionError('read only'), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__), patch.object(archive.os, 'fsync', side_effect=error):
                with self.assertRaises(type(error)):
                    self.build()
                self.assertEqual(list(self.root.iterdir()), [self.input])
        self.build()
        with patch.object(archive.os, 'fsync', side_effect=OSError(errno.ENOSPC, 'full')):
            with self.assertRaises(OSError):
                archive.restore_archive(self.path, self.restored, Mock())
        with self.assertRaises(KeyboardInterrupt):
            archive.restore_archive(self.path, self.restored, Mock(side_effect=KeyboardInterrupt()))
        self.assertEqual(set(self.root.iterdir()), {self.input, self.path})

    def test_reclaim_spares_live_stage_copied_markers_links_and_foreign_content(self):
        manifest = self.build()
        bundle = self.enterContext(ZipFile(self.path))
        with archive._restore_stage(self.restored, manifest) as stage:
            owned = stage / self.name
            owned.parent.mkdir()
            owned.write_bytes(b'ori')
            # A process still owns this stage. A copied marker must not confer
            # authority to remove a different tree, even with expected names.
            copied = self.root / '.a23-restore-copy'
            copied.mkdir()
            lock = copied / archive._LEASE
            lock.write_bytes(archive._stage_marker(stage.parent, self.restored, manifest))
            candidate = copied / 'data' / self.name
            candidate.parent.mkdir(parents=True)
            candidate.write_bytes(b'ori')
            self.assertEqual(archive._reclaim(self.restored, bundle, manifest, ()), 0)
            self.assertEqual(owned.read_bytes(), b'ori')
            self.assertEqual(candidate.read_bytes(), b'ori')

        lock.write_bytes(archive._stage_marker(copied, self.restored, manifest))
        extra = candidate.parent / 'business.txt'
        extra.write_bytes(b'private')
        self.assertEqual(archive._reclaim(self.restored, bundle, manifest, ()), 0)
        self.assertEqual(extra.read_bytes(), b'private')
        extra.unlink()
        original = Path.lstat

        def reparse(path):
            if path == candidate.parent:
                return Mock(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT, st_mode=stat.S_IFDIR)
            return original(path)

        with patch.object(Path, 'lstat', reparse):
            self.assertEqual(archive._reclaim(self.restored, bundle, manifest, ()), 0)
        candidate.write_bytes(b'mine')
        self.assertEqual(archive._reclaim(self.restored, bundle, manifest, ()), 0)
        self.assertEqual(candidate.read_bytes(), b'mine')
        self.assertEqual(self.input.read_bytes(), b'original')

    def test_preexisting_and_late_competing_destinations_are_never_replaced(self):
        def competitor():
            self.path.write_bytes(b'other')

        with self.assertRaises(FileExistsError):
            archive.create_archive(self.path, self.files, {}, before_publish=competitor)
        with self.assertRaises(FileExistsError):
            self.build()
        self.assertEqual(self.path.read_bytes(), b'other')
        self.path.unlink()
        self.build()
        with self.assertRaises(FileExistsError):
            archive.restore_archive(self.path, self.restored, lambda *args: self.restored.mkdir())
        with self.assertRaises(FileExistsError):
            archive.restore_archive(self.path, self.restored, Mock())
        self.assertEqual(list(self.restored.iterdir()), [])

    def test_second_digest_rejects_damage_to_staged_copy_before_business_validation(self):
        self.build()
        with patch.object(archive.shutil, 'copyfileobj', side_effect=lambda src, out, size: out.write(b'modified')):
            self.reject()

    def test_snapshot_rejects_sources_modified_before_publication(self):
        def change():
            self.input.write_bytes(b'new input')

        with self.assertRaises(archive.InvalidSnapshot):
            archive.create_archive(self.path, self.files, {}, before_publish=change)
        self.assertEqual(list(self.root.iterdir()), [self.input])
