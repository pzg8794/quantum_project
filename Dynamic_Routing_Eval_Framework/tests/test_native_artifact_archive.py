import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import Mock, patch

from daqr.config.native_artifact_archive import NativeArtifactArchive, verify_native_archive
from daqr.config.pipeline_backup_index import GitHubBackupIndexStore, GitHubRateLimited, GitHubUnavailable


class NativeArchiveTests(unittest.TestCase):
    def fixture(self, members):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(directory) / 'closed.tar.gz'
        with tarfile.open(path, 'w:gz') as archive:
            for name, content in members:
                entry = tarfile.TarInfo(name)
                entry.size = len(content)
                archive.addfile(entry, io.BytesIO(content))
        return path

    def test_archive_requires_exact_original_bytes_and_every_source_file(self):
        content = b'unchanged native state'
        manifest = dict(set='closed', files={'state.pkl': dict(bytes=len(content),
                        sha256=hashlib.sha256(content).hexdigest())})
        path = self.fixture([('closed/state.pkl', content)])
        self.assertEqual(verify_native_archive(path, manifest)['bytes'], path.stat().st_size)
        manifest['files']['missing.pkl'] = manifest['files']['state.pkl']
        with self.assertRaisesRegex(ValueError, 'every source'):
            verify_native_archive(path, manifest)

    def test_changed_source_and_escaping_path_cannot_be_verified(self):
        manifest = dict(set='closed', files={'state.pkl': dict(bytes=3, sha256='a' * 64)})
        with self.assertRaisesRegex(ValueError, 'differs'):
            verify_native_archive(self.fixture([('closed/state.pkl', b'bad')]), manifest)
        with self.assertRaisesRegex(ValueError, 'escapes'):
            verify_native_archive(self.fixture([('closed/../state.pkl', b'bad')]), manifest)

    def test_duplicate_or_unlisted_files_cannot_authorize_cleanup(self):
        content = b'native'
        manifest = dict(set='closed', files={'state.pkl': dict(bytes=len(content),
                        sha256=hashlib.sha256(content).hexdigest())})
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            verify_native_archive(self.fixture([('closed/state.pkl', content), ('closed/state.pkl', content)]), manifest)
        with self.assertRaisesRegex(ValueError, 'Unexpected'):
            verify_native_archive(self.fixture([('closed/unlisted.pkl', content)]), manifest)

    def test_git_failure_keeps_verified_drive_receipt_and_pending_publication(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        output = directory / 'publication.json'
        storage = dict(pipelineId='172', driveId='assigned-drive')
        publisher = NativeArtifactArchive(Mock(), storage, 'registered-execution', store=Mock())
        publisher.folder = Mock(return_value='assigned-parent')
        publisher.upload = Mock(side_effect=[dict(provider_id='archive', content_sha256='archive-digest'),
                                            dict(provider_id='manifest')])
        publisher.publish_git = Mock(side_effect=ConnectionError('Git unavailable'))
        manifest = dict(pipeline='Pipeline_172', execution='registered-execution',
                        set='C2-Default-T-s1-10', root='/native', snapshotSha256='snapshot',
                        files={'state.pkl': dict(bytes=6, sha256='checksum')})
        with patch('daqr.config.native_artifact_archive.verify_native_archive',
                   return_value=dict(sha256='archive-digest', bytes=20)):
            result = publisher.publish(directory / 'archive.tar.gz', manifest, output)
        self.assertTrue(result['driveVerified'])
        self.assertIn('Git unavailable', result['gitPending'])
        self.assertEqual(json.loads(output.read_text()), result)
        self.assertEqual(result['sourceBytes'], 6)

    def test_wrong_execution_cannot_publish_or_authorize_cleanup(self):
        publisher = NativeArtifactArchive(Mock(), dict(pipelineId='172', driveId='assigned-drive'),
                                          'registered-execution', store=Mock())
        publisher.upload = Mock()
        with self.assertRaisesRegex(ValueError, 'differs'):
            publisher.publish('unused', dict(pipeline='Pipeline_173', execution='registered-execution',
                                            set='C3-Default-T-s1-10'), 'unused')
        publisher.upload.assert_not_called()

    def test_pending_git_reference_reuses_same_assigned_drive_archive(self):
        publisher = NativeArtifactArchive(Mock(), dict(pipelineId='172', driveId='assigned-drive'),
                                          'registered-execution', store=Mock())
        publisher.publish_git = Mock(return_value=dict(commit='verified-commit'))
        receipt = dict(pipeline='Pipeline_172', execution='registered-execution',
                       set='C2-Default-T-s1-10', driveVerified=True, gitPending='offline',
                       archive=dict(drive_root_id='assigned-drive', content_sha256='archive-sha'),
                       manifest=dict(drive_root_id='assigned-drive'), files={'retained': 'metadata'})
        result = publisher.retry_git(receipt)
        self.assertEqual(result['git'], dict(commit='verified-commit'))
        self.assertIsNone(result['gitPending'])
        self.assertEqual(result['archive'], receipt['archive'])
        self.assertEqual(receipt['gitPending'], 'offline')
        self.assertNotIn('files', publisher.publish_git.call_args.args[1])
        receipt['manifest']['drive_root_id'] = 'wrong-drive'
        with self.assertRaisesRegex(ValueError, 'another execution or Drive'):
            publisher.retry_git(receipt)

    def test_background_drive_and_git_retries_preserve_native_files_and_receipts(self):
        from daqr.config.publication_retry import PublicationRetryScheduler

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        archive, output = directory / 'native.tar.gz', directory / 'publication.json'
        archive.write_bytes(b'unchanged closed native archive')
        publisher = NativeArtifactArchive(Mock(), dict(pipelineId='172', driveId='assigned-drive'),
                                          'registered-execution', store=Mock())
        manifest = dict(pipeline='Pipeline_172', set='C2-Default-T-s1-10')
        receipt = dict(driveVerified=True, gitPending='offline', execution='registered-execution')
        attempts = []

        def drive(*_args):
            attempts.append('drive')
            self.assertEqual(archive.read_bytes(), b'unchanged closed native archive')
            if attempts.count('drive') == 1:
                raise ConnectionError('Drive unavailable')
            output.write_text(json.dumps(receipt))
            return receipt

        def git(saved):
            attempts.append('git')
            self.assertTrue(saved['driveVerified'])
            if attempts.count('git') == 1:
                raise GitHubRateLimited(.03)
            return {**saved, 'gitPending': None, 'git': {'commit': 'verified'}}

        publisher.publish_drive = Mock(side_effect=drive)
        publisher.retry_git = Mock(side_effect=git)
        scheduler = PublicationRetryScheduler(min_delay=.01, max_delay=.02)
        try:
            key = publisher.queue_publication(scheduler, archive, manifest, output)
            self.assertTrue(scheduler.drain(2))
            self.assertEqual(scheduler.status('drive', key)['state'], 'succeeded')
            self.assertEqual(scheduler.status('git', key)['state'], 'succeeded')
            self.assertEqual(attempts, ['drive', 'drive', 'git', 'git'])
            self.assertEqual(json.loads(output.read_bytes())['git'], {'commit': 'verified'})
            self.assertTrue(archive.is_file())
            self.assertFalse(output.with_suffix('.pending.json').exists())
        finally:
            scheduler.close(drain=False, timeout=2)

    def test_blocked_git_does_not_hold_up_the_next_drive_upload(self):
        from daqr.config.publication_retry import PublicationRetryScheduler

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        archive = directory / 'native.tar.gz'
        archive.write_bytes(b'closed native artifact')
        publisher = NativeArtifactArchive(Mock(), dict(pipelineId='172', driveId='assigned-drive'),
                                          'registered-execution', store=Mock())
        started_git, release_git, second_drive = Event(), Event(), Event()

        def drive(_archive, manifest, output):
            receipt = dict(driveVerified=True, set=manifest['set'])
            Path(output).write_text(json.dumps(receipt))
            if manifest['set'] == 'second':
                second_drive.set()
            return receipt

        def git(receipt):
            started_git.set()
            self.assertTrue(release_git.wait(2))
            return {**receipt, 'gitPending': None}

        publisher.publish_drive = Mock(side_effect=drive)
        publisher.retry_git = Mock(side_effect=git)
        scheduler = PublicationRetryScheduler(min_delay=.01, max_delay=.02)
        try:
            publisher.queue_publication(scheduler, archive,
                dict(pipeline='Pipeline_172', set='first'), directory / 'first.json')
            self.assertTrue(started_git.wait(2))
            second = publisher.queue_publication(scheduler, archive,
                dict(pipeline='Pipeline_172', set='second'), directory / 'second.json')
            self.assertTrue(second_drive.wait(2))
            self.assertFalse(release_git.is_set())
            release_git.set()
            self.assertTrue(scheduler.drain(2))
            self.assertEqual(scheduler.status('drive', second)['state'], 'succeeded')
        finally:
            release_git.set()
            scheduler.close(drain=False, timeout=2)

    def test_native_git_adapter_preserves_retryable_auth_and_transport_failures(self):
        store = GitHubBackupIndexStore()
        for status in (401, 403):
            response = subprocess.CompletedProcess([], 1,
                f'HTTP/2.0 {status} Unauthorized\r\ncontent-type: application/json\r\n\r\n{{}}'.encode(), b'unauthorized')
            with self.subTest(status=status), patch('daqr.config.pipeline_backup_index.subprocess.run', return_value=response):
                with self.assertRaises(GitHubUnavailable):
                    store.api('git/refs/heads/main')
        response = subprocess.CompletedProcess([], 1, b'', b'dial tcp: no such host')
        with patch('daqr.config.pipeline_backup_index.subprocess.run', return_value=response):
            with self.assertRaises(GitHubUnavailable):
                store.api('git/refs/heads/main')
        with patch('daqr.config.pipeline_backup_index.subprocess.run', side_effect=subprocess.TimeoutExpired('gh', 60)):
            with self.assertRaises(GitHubUnavailable):
                store.api('git/refs/heads/main')
        response = subprocess.CompletedProcess([], 1, b'HTTP/2.0 422 Invalid\r\n\r\n{}', b'invalid data')
        with patch('daqr.config.pipeline_backup_index.subprocess.run', return_value=response):
            with self.assertRaises(RuntimeError) as raised:
                store.api('git/refs/heads/main')
            self.assertNotIsInstance(raised.exception, GitHubUnavailable)


if __name__ == '__main__':
    unittest.main()
