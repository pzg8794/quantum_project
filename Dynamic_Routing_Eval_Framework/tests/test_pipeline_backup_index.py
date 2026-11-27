import base64
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from daqr.config.pipeline_backup_index import (
    GitHubBackupIndexStore, blob_sha, drive_backup_indexes, encoded_index,
    synchronize_backup_index, wait_for_github)

DRIVE = 'pipeline-drive'
STORAGE = {'pipelineId': '157', 'driveId': DRIVE}


def entry(identity, name, parent=DRIVE, folder=False):
    return dict(id=identity, name=name, parents=[parent], driveId=DRIVE,
                mimeType='application/vnd.google-apps.folder' if folder else 'application/octet-stream')


def service(rows):
    drive = Mock()
    drive.files.return_value.list.return_value.execute.return_value = {'files': rows}
    return drive


class MemoryStore:
    def __init__(self, documents=None, foreign=False):
        self.documents = documents or {}
        self.foreign = foreign
        self.calls = []

    def snapshot(self, pipeline_id, read_indexes=True):
        self.calls.append(('snapshot', pipeline_id))
        return dict(head='head', root='root', foreign_data=self.foreign,
            indexes={path: blob_sha(content) for path, content in self.documents.items()},
            contents=self.documents if read_indexes else {})

    def commit(self, pipeline_id, snapshot, documents):
        self.calls.append(('commit', pipeline_id))
        if self.documents == documents:
            return None
        self.documents = documents
        return 'published-commit'

    def verify_binding(self, storage, snapshot):
        if storage != STORAGE:
            raise ValueError('Mismatched pipeline Drive')


class BackupIndexTests(unittest.TestCase):
    def test_resume_waits_for_primary_quota_then_reads_the_same_ref(self):
        endpoint = 'git/ref/heads/main'
        limited = Mock(returncode=1, stdout=(
            b'HTTP/2.0 403 Forbidden\nX-Ratelimit-Remaining: 0\r\n'
            b'X-Ratelimit-Reset: 10030\r\n\r\n{"message":"API rate limit exceeded"}'))
        healthy = Mock(returncode=0, stdout=b'HTTP/2.0 200 OK\nHeader: value\r\n\r\n{"object":{"sha":"commit"}}')
        with (patch('daqr.config.pipeline_backup_index.subprocess.run', side_effect=[limited, healthy]) as execute,
              patch('daqr.config.pipeline_backup_index.time.time', return_value=10000),
              patch('daqr.config.pipeline_backup_index.time.sleep') as sleep):
            self.assertEqual(wait_for_github(GitHubBackupIndexStore().api, endpoint)['object']['sha'], 'commit')
        sleep.assert_called_once_with(32)
        self.assertEqual(execute.call_args_list[0].args, execute.call_args_list[1].args)

    def test_permission_failure_is_not_treated_as_quota(self):
        forbidden = Mock(returncode=1, stdout=(
            b'HTTP/2.0 403 Forbidden\nX-Ratelimit-Remaining: 50\r\n\r\n{"message":"Access denied"}'))
        with (patch('daqr.config.pipeline_backup_index.subprocess.run', return_value=forbidden) as execute,
              patch('daqr.config.pipeline_backup_index.time.sleep') as sleep):
            with self.assertRaisesRegex(RuntimeError, 'backup-index request failed'):
                wait_for_github(GitHubBackupIndexStore().api, 'git/ref/heads/main')
        execute.assert_called_once()
        sleep.assert_not_called()

    def test_notebook_forced_color_environment_is_not_inherited_by_json_protocol(self):
        store = GitHubBackupIndexStore()
        result = Mock(returncode=0, stdout=b'{"object":{"sha":"commit"}}')
        with patch.dict(os.environ, {'GH_FORCE_TTY':'100%', 'CLICOLOR_FORCE':'1', 'FORCE_COLOR':'1'}), \
                patch('daqr.config.pipeline_backup_index.subprocess.run', return_value=result) as execute:
            self.assertEqual(store.api('git/ref/heads/main')['object']['sha'], 'commit')
            environment = execute.call_args.kwargs['env']
            self.assertEqual(environment['NO_COLOR'], '1')
            for name in ('GH_FORCE_TTY', 'CLICOLOR_FORCE', 'FORCE_COLOR'):
                self.assertNotIn(name, environment)
            self.assertEqual(os.environ['GH_FORCE_TTY'], '100%')

    def test_non_json_responses_are_controlled_pending_errors_not_decode_crashes(self):
        for content in (b'', b'\x1b[32m{}\x1b[0m', b'<html>upstream error</html>', b'[]'):
            with self.subTest(content=content), \
                    patch('daqr.config.pipeline_backup_index.subprocess.run', return_value=Mock(returncode=0, stdout=content)):
                with self.assertRaises(RuntimeError):
                    GitHubBackupIndexStore().api('git/ref/heads/main')

    def test_mirrors_folders_as_plain_filename_to_drive_path_dictionaries(self):
        drive = service([entry('logs', 'quantum_logs', folder=True),
            entry('lake', 'quantum_data_lake', folder=True),
            entry('states', 'framework_state', 'lake', folder=True),
            entry('day', 'day_20261115', 'states', folder=True),
            entry('empty', 'empty', 'lake', folder=True),
            entry('state', 'Original state.pkl', 'day'),
            entry('log', 'S1T_log.txt', 'logs'), entry('manifest', 'manifest.json')])
        documents = drive_backup_indexes(drive, DRIVE)
        self.assertEqual(set(documents), {'backup_index.json', 'quantum_logs/backup_index.json',
            'quantum_data_lake/backup_index.json', 'quantum_data_lake/empty/backup_index.json',
            'quantum_data_lake/framework_state/backup_index.json',
            'quantum_data_lake/framework_state/day_20261115/backup_index.json'})
        self.assertEqual(json.loads(documents['quantum_data_lake/framework_state/day_20261115/backup_index.json']),
            {'Original state.pkl': 'gdrive://pipeline-drive/quantum_data_lake/framework_state/day_20261115/Original state.pkl'})
        self.assertEqual(json.loads(documents['quantum_data_lake/empty/backup_index.json']), {})
        drive.files.return_value.list.assert_called_once()
        self.assertEqual(drive.files.return_value.list.call_args.kwargs['driveId'], DRIVE)

    def test_existing_data_skips_before_any_drive_operation(self):
        drive = Mock()
        store = MemoryStore({'backup_index.json': encoded_index({'saved.pkl': 'original-path'})})
        result = synchronize_backup_index(drive, STORAGE, store=store)
        self.assertEqual(result['status'], 'skipped')
        drive.assert_not_called()
        self.assertEqual(drive.mock_calls, [])
        self.assertEqual(store.calls, [('snapshot', '157')])

    def test_empty_metadata_mirror_can_initialize_and_overwrite_is_explicit(self):
        store = MemoryStore({'backup_index.json': encoded_index({})})
        drive = service([entry('state', 'saved.pkl')])
        self.assertEqual(synchronize_backup_index(drive, STORAGE, store=store)['status'], 'published')
        drive.files.return_value.list.reset_mock()
        self.assertEqual(synchronize_backup_index(drive, STORAGE, store=store)['status'], 'skipped')
        drive.files.return_value.list.assert_not_called()
        self.assertEqual(synchronize_backup_index(drive, STORAGE, store=store, overwrite=True)['status'], 'unchanged')

    def test_foreign_or_invalid_existing_data_is_preserved_without_overwrite(self):
        for store in (MemoryStore(foreign=True), MemoryStore({'backup_index.json': b'not json'})):
            drive = Mock()
            self.assertEqual(synchronize_backup_index(drive, STORAGE, store=store)['status'], 'skipped')
            self.assertEqual(drive.mock_calls, [])
        with self.assertRaises(ValueError):
            synchronize_backup_index(Mock(), STORAGE, overwrite='true', store=MemoryStore())

    def test_overwrite_true_replaces_old_mapping_with_current_drive_tree(self):
        store = MemoryStore({'old/backup_index.json': encoded_index({'old.pkl': 'old-path'})})
        drive = service([entry('current', 'current.pkl')])
        result = synchronize_backup_index(drive, STORAGE, overwrite=True, store=store)
        self.assertEqual(result['status'], 'published')
        self.assertEqual(set(store.documents), {'backup_index.json'})
        self.assertEqual(json.loads(store.documents['backup_index.json']),
            {'current.pkl': 'gdrive://pipeline-drive/current.pkl'})

    def test_ambiguous_or_foreign_drive_paths_are_not_published(self):
        invalid_sets = [
            [entry('one', 'same.pkl'), entry('two', 'same.pkl')],
            [entry('one', 'same', folder=True), entry('two', 'same', folder=True)],
            [entry('file', 'state.pkl', 'outside')],
            [entry('one', 'one', 'two', True), entry('two', 'two', 'one', True)],
            [entry('folder', 'backup_index.json', folder=True)],
            [dict(entry('file', 'state.pkl'), driveId='other-drive')],
            [entry('file', '../state.pkl')]]
        for rows in invalid_sets:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                drive_backup_indexes(service(rows), DRIVE)

    def test_paginated_drive_listing_preserves_all_entries(self):
        drive = Mock()
        drive.files.return_value.list.return_value.execute.side_effect = [
            {'files': [entry('first', 'first.pkl')], 'nextPageToken': 'page-two'},
            {'files': [entry('second', 'second.pkl')]}]
        documents = drive_backup_indexes(drive, DRIVE)
        self.assertEqual(len(json.loads(documents['backup_index.json'])), 2)
        self.assertEqual(drive.files.return_value.list.call_count, 2)

    def test_atomic_git_commit_only_changes_index_paths_and_never_forces(self):
        store = GitHubBackupIndexStore()
        store.api = Mock(side_effect=[{'sha': 'new-tree'}, {'sha': 'new-commit'}, {}])
        documents = {'backup_index.json': encoded_index({'new.pkl': 'drive-path'})}
        snapshot = dict(head='original-head', root='original-tree',
            indexes={'obsolete/backup_index.json': 'old-blob'})
        store.snapshot = Mock(return_value={'indexes': {path: blob_sha(content) for path, content in documents.items()}})
        self.assertEqual(store.commit('157', snapshot, documents), 'new-commit')
        tree_request = store.api.call_args_list[0].args[1]
        self.assertEqual(tree_request['base_tree'], 'original-tree')
        self.assertEqual({row['path'] for row in tree_request['tree']},
            {'Pipeline_157/backup_index.json', 'Pipeline_157/obsolete/backup_index.json'})
        self.assertEqual(store.api.call_args_list[1].args[1]['parents'], ['original-head'])
        self.assertEqual(store.api.call_args_list[2].args[1], {'sha': 'new-commit', 'force': False})
        self.assertNotIn('PIPELINE.md', str(tree_request))

    def test_conflicting_git_branch_update_fails_without_retry_or_force(self):
        store = GitHubBackupIndexStore()
        store.api = Mock(side_effect=[{'sha': 'new-tree'}, {'sha': 'new-commit'}, RuntimeError('branch advanced')])
        with self.assertRaises(RuntimeError):
            store.commit('157', dict(head='old-head', root='old-tree', indexes={}),
                {'backup_index.json': encoded_index({'state.pkl': 'path'})})
        self.assertEqual(store.api.call_count, 3)

    def test_canonical_storage_mismatch_stops_before_drive_queries(self):
        drive = Mock()
        with self.assertRaises(ValueError):
            synchronize_backup_index(drive, dict(STORAGE, driveId='wrong-drive'), store=MemoryStore())
        self.assertEqual(drive.mock_calls, [])
        store = GitHubBackupIndexStore()
        record = dict(schema='quantum-crisp-pipeline/v1', pipeline_id=157, storage=STORAGE)
        text = '<!-- CRISP-PIPELINE-RECORD -->\n```json\n' + json.dumps(record) + '\n```'
        store.api = Mock(return_value={'content': base64.b64encode(text.encode()).decode()})
        store.verify_binding(STORAGE, {'record_sha': 'record-blob'})
        with self.assertRaises(ValueError):
            store.verify_binding(dict(STORAGE, driveId='wrong-drive'), {'record_sha': 'record-blob'})

    def test_repeating_page_token_is_bounded(self):
        drive = Mock()
        drive.files.return_value.list.return_value.execute.return_value = {'files': [], 'nextPageToken': 'same'}
        with self.assertRaises(ValueError):
            drive_backup_indexes(drive, DRIVE)
        self.assertEqual(drive.files.return_value.list.call_count, 2)

    def test_new_drive_binding_updates_pipeline_and_canonical_index_together(self):
        record = dict(schema='quantum-crisp-pipeline/v1', pipeline_id=157, status={'prepared': False})
        text = '<!-- CRISP-PIPELINE-RECORD -->\n```json\n' + json.dumps(record) + '\n```'
        management = dict(schema='quantum-crisp-management/v1', pipelines=[
            dict(pipeline_id=157, record={'path': 'Pipeline_157/PIPELINE.md'}, status={'prepared': False}),
            dict(pipeline_id=156, marker='preserve')])
        index_text = '<!-- CRISP-MANAGEMENT-RECORD -->\n```json\n' + json.dumps(management) + '\n```'
        store = GitHubBackupIndexStore()
        store.api = Mock(side_effect=[{'content': base64.b64encode(index_text.encode()).decode()},
            {'sha': 'bound-tree'}, {'sha': 'bound-commit'}, {}])
        observed = dict(record=dict(record, storage=STORAGE))
        store.snapshot = Mock(return_value=observed)
        result = store.bind_storage(STORAGE, dict(record=record, record_text=text,
            management_sha='index-blob', head='original-head', root='original-root'))
        self.assertIs(result, observed)
        changes = store.api.call_args_list[1].args[1]['tree']
        self.assertEqual({entry['path'] for entry in changes}, {'MANAGEMENT.md', 'Pipeline_157/PIPELINE.md'})
        index = next(entry['content'] for entry in changes if entry['path'] == 'MANAGEMENT.md')
        self.assertIn('preserve', index)
        self.assertIn('"prepared": false', index)
        self.assertEqual(store.api.call_args_list[3].args[1], {'sha': 'bound-commit', 'force': False})


if __name__ == '__main__':
    unittest.main()
