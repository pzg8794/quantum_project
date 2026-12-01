import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'notebooks'))

from cohort_run_publication import SharedCohortStore
from cohort_versions import CohortVersions
from daqr.config.github_metadata import MAX_METADATA_BYTES, read_github_metadata, read_raw_metadata
from daqr.config.pipeline_backup_index import GitHubBackupIndexStore, GitHubRateLimited
from daqr.config.tae_workflow import WorkflowStore
from p155_github_checkpoint_store import GitHubCheckpointStore


REPOSITORY = 'owner/checkpoints'
COMMIT = 'a' * 40
TREE = 'b' * 40
DATA = b'{"cohort":"S1T","experiments":{}}'
BLOB = hashlib.sha1(f'blob {len(DATA)}\0'.encode() + DATA).hexdigest()


def graphql(**fields):
    return json.dumps({'data': {'repository': dict(
        nameWithOwner=REPOSITORY, isPrivate=True, **fields)}}).encode()


def git_object(kind, identity, **fields):
    return dict(__typename=kind, oid=identity, **fields)


def primary_error(code=403, remaining='0'):
    return HTTPError('https://api.github.com/repos/' + REPOSITORY, code, 'quota',
                     {'X-RateLimit-Remaining': remaining, 'X-RateLimit-Reset': '10030'}, None)


class MetadataReadTests(unittest.TestCase):
    def test_private_repository_and_ref_shapes_use_authenticated_queries(self):
        responses = [graphql(), graphql(ref=dict(target=git_object('Commit', COMMIT)))]
        with patch('daqr.config.github_metadata.subprocess.check_output', side_effect=responses) as execute:
            self.assertEqual(read_github_metadata(REPOSITORY, ''), {'private': True})
            result = read_github_metadata(REPOSITORY, '/git/ref/heads/main')
        self.assertEqual(result, dict(ref='refs/heads/main', object=dict(type='commit', sha=COMMIT)))
        for call in execute.call_args_list:
            self.assertEqual(call.args[0][:3], ['gh', 'api', 'graphql'])
            self.assertIn('query=query(', call.args[0][4])
            self.assertNotIn('mutation', str(call))
            self.assertEqual(call.kwargs['env']['GH_PAGER'], 'cat')

    def test_commit_and_tree_preserve_exact_sha_size_and_mode(self):
        entry = dict(name='run.json', oid=BLOB, type='blob', mode=0o100644,
                     object=dict(byteSize=len(DATA)))
        responses = [graphql(object=git_object('Commit', COMMIT, tree=dict(oid=TREE))),
                     graphql(object=git_object('Tree', TREE, entries=[entry]))]
        with patch('daqr.config.github_metadata.subprocess.check_output', side_effect=responses):
            self.assertEqual(read_github_metadata(REPOSITORY, 'git/commits/' + COMMIT),
                             dict(sha=COMMIT, tree=dict(sha=TREE)))
            tree = read_github_metadata(REPOSITORY, 'git/trees/' + TREE)
        self.assertEqual(tree, dict(sha=TREE, truncated=False, tree=[dict(
            path='run.json', sha=BLOB, type='blob', size=len(DATA), mode='100644')]))

    def test_recursive_tree_is_bounded_and_retains_relative_paths(self):
        subtree = 'c' * 40
        directory = dict(name='metadata', oid=subtree, type='tree', mode=0o040000, object={})
        blob = dict(name='run.json', oid=BLOB, type='blob', mode=0o100644,
                    object=dict(byteSize=len(DATA)))
        responses = [graphql(object=git_object('Tree', TREE, entries=[directory])),
                     graphql(object=git_object('Tree', subtree, entries=[blob]))]
        with patch('daqr.config.github_metadata.subprocess.check_output', side_effect=responses):
            result = read_github_metadata(REPOSITORY, 'git/trees/' + TREE + '?recursive=1')
        self.assertEqual([entry['path'] for entry in result['tree']], ['metadata', 'metadata/run.json'])
        self.assertFalse(result['truncated'])
        responses = [graphql(object=git_object('Tree', TREE, entries=[dict(directory, oid=TREE)]))] * 34
        with patch('daqr.config.github_metadata.subprocess.check_output', side_effect=responses):
            with self.assertRaisesRegex(ValueError, 'Bounded metadata tree'):
                read_github_metadata(REPOSITORY, 'git/trees/' + TREE + '?recursive=1')

    def test_blob_text_is_proved_against_git_sha_and_size(self):
        blob = git_object('Blob', BLOB, byteSize=len(DATA), isBinary=False, isTruncated=False,
                          text=DATA.decode())
        with patch('daqr.config.github_metadata.subprocess.check_output', return_value=graphql(object=blob)):
            result = read_github_metadata(REPOSITORY, 'git/blobs/' + BLOB)
        self.assertEqual(result, dict(sha=BLOB, size=len(DATA), encoding='base64',
                                     content=base64.b64encode(DATA).decode()))
        for changed in (dict(blob, text='{}'), dict(blob, byteSize=1),
                        dict(blob, isBinary=True), dict(blob, isTruncated=True)):
            with self.subTest(changed=changed):
                with patch('daqr.config.github_metadata.subprocess.check_output',
                           return_value=graphql(object=changed)):
                    with self.assertRaises(ValueError):
                        read_github_metadata(REPOSITORY, 'git/blobs/' + BLOB)

    def test_contents_pin_ref_then_prove_authenticated_raw_bytes(self):
        responses = [graphql(object=git_object('Commit', COMMIT, tree=dict(oid=TREE))),
                     graphql(object=git_object('Blob', BLOB, byteSize=len(DATA), isBinary=False))]
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 200
        response.read.return_value = DATA
        with (patch('daqr.config.github_metadata.subprocess.check_output', side_effect=responses) as execute,
              patch('daqr.config.github_metadata.HTTPSConnection', return_value=connection) as connect):
            result = read_github_metadata(REPOSITORY, '/contents/run.json?ref=main', token='same-token')
        self.assertEqual(result['sha'], BLOB)
        self.assertEqual(result['size'], len(DATA))
        self.assertEqual(result['type'], 'file')
        self.assertEqual(base64.b64decode(result['content']), DATA)
        self.assertIn('expression=' + COMMIT + ':run.json', execute.call_args.args[0])
        connect.assert_called_once_with('raw.githubusercontent.com', timeout=20)
        connection.request.assert_called_once_with('GET', f'/{REPOSITORY}/{COMMIT}/run.json',
            headers={'Authorization': 'Bearer same-token', 'Accept-Encoding': 'identity',
                     'User-Agent': 'tae-github-metadata'})
        response.read.assert_called_once_with(len(DATA) + 1)
        connection.close.assert_called_once()

    def test_private_authentication_and_identity_fail_closed(self):
        for response in (json.dumps({'errors': [{'message': 'denied'}]}).encode(),
                         json.dumps({'data': {'repository': dict(nameWithOwner=REPOSITORY,
                                                                 isPrivate=False)}}).encode(),
                         graphql(name='irrelevant').replace(REPOSITORY.encode(), b'other/repository'),
                         b' ' * (MAX_METADATA_BYTES + 1)):
            with self.subTest(response=response[:60]):
                with patch('daqr.config.github_metadata.subprocess.check_output', return_value=response):
                    with self.assertRaises(ValueError):
                        read_github_metadata(REPOSITORY, '')
        with patch('daqr.config.github_metadata.subprocess.check_output', return_value=graphql(
                object=git_object('Commit', 'd' * 40, tree=dict(oid=TREE)))):
            with self.assertRaisesRegex(ValueError, 'differs from its pin'):
                read_github_metadata(REPOSITORY, 'git/commits/' + COMMIT)

    def test_unsupported_endpoints_never_reach_network(self):
        endpoints = ('https://other.example/contents/run.json', '//other.example/run.json',
                     '/contents/../run.json', '/contents/%2e%2e/run.json',
                     '/contents/run.pkl', '/contents/run.json?ref=main&ref=other',
                     '/contents/run.json?ref=main#other', '/contents/run.json?other=1',
                     '/git/refs/heads/main', '/git/blobs', '/git/commits/main',
                     '/git/trees/' + TREE + '?recursive=2', '/branches?per_page=100')
        with (patch('daqr.config.github_metadata.subprocess.check_output') as execute,
              patch('daqr.config.github_metadata.HTTPSConnection') as connect):
            for endpoint in endpoints:
                with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                    read_github_metadata(REPOSITORY, endpoint)
        execute.assert_not_called()
        connect.assert_not_called()

    def test_raw_metadata_never_follows_redirects_or_accepts_changed_bytes(self):
        for status, data, error in ((302, DATA, OSError), (404, DATA, OSError),
                                    (200, DATA[:-1], ValueError), (200, b'{}', ValueError)):
            connection = Mock()
            connection.getresponse.return_value.status = status
            connection.getresponse.return_value.read.return_value = data
            with patch('daqr.config.github_metadata.HTTPSConnection', return_value=connection):
                with self.subTest(status=status, data=data), self.assertRaises(error):
                    read_raw_metadata(REPOSITORY, COMMIT, 'run.json', len(DATA), BLOB, token='fixture')
            connection.close.assert_called_once()


class QuotaOptInTests(unittest.TestCase):
    def store(self, enabled=True, wait=False):
        store = object.__new__(GitHubCheckpointStore)
        store.repository, store._token = REPOSITORY, 'fixture'
        store.quota_metadata_fallback, store.wait_for_quota = enabled, wait
        return store

    def test_checkpoint_constructor_enables_fallback_before_private_check(self):
        with (patch('p155_github_checkpoint_store.subprocess.check_output', return_value='fixture'),
              patch('p155_github_checkpoint_store._read_response', side_effect=primary_error()),
              patch('p155_github_checkpoint_store.read_github_metadata', return_value={'private': True}) as fallback,
              patch('daqr.config.pipeline_backup_index.time.sleep') as sleep):
            store = SharedCohortStore(REPOSITORY, wait_for_quota=True, quota_metadata_fallback=True)
        self.assertTrue(store.quota_metadata_fallback)
        fallback.assert_called_once_with(REPOSITORY, '', token='fixture', context={})
        sleep.assert_not_called()

    def test_checkpoint_constructor_defaults_to_no_fallback(self):
        with (patch('p155_github_checkpoint_store.subprocess.check_output', return_value='fixture'),
              patch('p155_github_checkpoint_store._read_response', return_value={'private': True})):
            store = SharedCohortStore(REPOSITORY)
        self.assertFalse(store.quota_metadata_fallback)

    def test_checkpoint_only_explicit_primary_read_quota_uses_fallback(self):
        for code, remaining, enabled, expected in ((403, '0', True, True), (403, '0', False, False),
                                                   (403, '1', True, False), (401, '0', True, False),
                                                   (429, '0', True, False)):
            error = primary_error(code, remaining)
            with (patch('p155_github_checkpoint_store._read_response', side_effect=error),
                  patch('p155_github_checkpoint_store.read_github_metadata', return_value={'private': True}) as fallback):
                if expected:
                    self.assertEqual(self.store(enabled)._api(''), {'private': True})
                else:
                    with self.assertRaises(HTTPError) as caught:
                        self.store(enabled)._api('')
                    self.assertIs(caught.exception, error)
                self.assertEqual(fallback.call_count, int(expected))

    def test_checkpoint_fallback_failure_preserves_original_quota(self):
        error = primary_error()
        with (patch('p155_github_checkpoint_store._read_response', side_effect=error),
              patch('p155_github_checkpoint_store.read_github_metadata', side_effect=ValueError('unavailable'))):
            with self.assertRaises(HTTPError) as caught:
                self.store()._api('/git/ref/heads/main')
        self.assertIs(caught.exception, error)

    def test_checkpoint_fallback_failure_keeps_established_quota_wait(self):
        responses = iter((primary_error(), {'private': True}))

        def fetch(*args):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        with (patch('p155_github_checkpoint_store._read_response', side_effect=fetch) as request,
              patch('p155_github_checkpoint_store.read_github_metadata', side_effect=OSError('unavailable')),
              patch('daqr.config.pipeline_backup_index.time.time', return_value=10000),
              patch('daqr.config.pipeline_backup_index.time.sleep') as sleep):
            self.assertEqual(self.store(wait=True)._api(''), {'private': True})
        sleep.assert_called_once_with(32)
        self.assertEqual(request.call_count, 2)

    def test_checkpoint_writes_never_use_fallback(self):
        for method in ('POST', 'PATCH', 'DELETE', 'PUT', 'GET'):
            error = primary_error()
            with (patch('p155_github_checkpoint_store.urlopen', side_effect=error),
                  patch('p155_github_checkpoint_store.read_github_metadata') as fallback):
                with self.subTest(method=method), self.assertRaises(HTTPError):
                    self.store()._api('/git/refs/heads/main', payload={'force': False}, method=method)
            fallback.assert_not_called()

    def test_backup_index_only_opted_in_primary_reads_use_fallback(self):
        for code, remaining, enabled, method, payload, expected in (
                (403, '0', True, None, None, True), (403, '0', False, None, None, False),
                (403, '1', True, None, None, False), (429, '0', True, None, None, False),
                (403, '0', True, 'PATCH', {'force': False}, False),
                (403, '0', True, 'POST', None, False)):
            store = GitHubBackupIndexStore()
            store.quota_metadata_fallback = enabled
            response = Mock(returncode=1, stdout=(f'HTTP/2.0 {code} Forbidden\r\n'
                f'X-RateLimit-Remaining: {remaining}\r\nX-RateLimit-Reset: 10030\r\n\r\n{{}}').encode())
            with (patch('daqr.config.pipeline_backup_index.subprocess.run', return_value=response),
                  patch('daqr.config.pipeline_backup_index.read_github_metadata', return_value={'private': True}) as fallback):
                if expected:
                    self.assertEqual(store.api('git/ref/heads/main', payload, method), {'private': True})
                else:
                    with self.assertRaises(RuntimeError):
                        store.api('git/ref/heads/main', payload, method)
                self.assertEqual(fallback.call_count, int(expected))

    def test_backup_index_fallback_failure_preserves_quota_kind(self):
        store = GitHubBackupIndexStore()
        store.quota_metadata_fallback = True
        limited = Mock(returncode=1, stdout=(b'HTTP/2.0 403 Forbidden\r\n'
            b'X-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: 10030\r\n\r\n{}'))
        with (patch('daqr.config.pipeline_backup_index.subprocess.run', return_value=limited),
              patch('daqr.config.pipeline_backup_index.read_github_metadata', side_effect=OSError('unavailable'))):
            with self.assertRaises(GitHubRateLimited) as caught:
                store.api('git/ref/heads/main')
        self.assertTrue(caught.exception.primary)

    def test_workflow_load_primary_quota_uses_pinned_raw_for_truncated_index_blob(self):
        workflow_commit = 'c' * 40
        index = {'Pipeline_165': {'version': workflow_commit}}
        index_data = json.dumps(index).encode()
        workflow_data = json.dumps(dict(pipeline='Pipeline_165', allocators={})).encode()
        index_sha = hashlib.sha1(f'blob {len(index_data)}\0'.encode() + index_data).hexdigest()
        workflow_sha = hashlib.sha1(f'blob {len(workflow_data)}\0'.encode() + workflow_data).hexdigest()
        responses = iter([
            graphql(ref=dict(target=git_object('Commit', COMMIT))),
            graphql(object=git_object('Commit', COMMIT, tree=dict(oid=TREE))),
            graphql(object=git_object('Tree', TREE, entries=[dict(
                name='index.json', oid=index_sha, type='blob', mode=0o100644,
                object=dict(byteSize=len(index_data)))])),
            graphql(object=git_object('Blob', index_sha, byteSize=len(index_data),
                                      isBinary=False, isTruncated=True, text=None)),
            graphql(object=git_object('Commit', workflow_commit, tree=dict(oid=TREE))),
            graphql(object=git_object('Blob', workflow_sha, byteSize=len(workflow_data), isBinary=False)),
        ])

        def execute(command, **kwargs):
            return b'fixture' if command[:3] == ['gh', 'auth', 'token'] else next(responses)

        store = WorkflowStore()
        store.repository, store.quota_metadata_fallback = REPOSITORY, True
        limited = Mock(returncode=1, stdout=(b'HTTP/2.0 403 Forbidden\r\n'
            b'X-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: 10030\r\n\r\n{}'))
        connection = Mock()
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.side_effect = [index_data, workflow_data]
        with (patch('daqr.config.pipeline_backup_index.subprocess.run', return_value=limited),
              patch('daqr.config.github_metadata.subprocess.check_output', side_effect=execute),
              patch('daqr.config.github_metadata.HTTPSConnection', return_value=connection),
              patch('daqr.config.pipeline_backup_index.time.sleep') as sleep):
            head, actual_index, workflow = store.load('Pipeline_165')
        self.assertEqual((head, actual_index, workflow['pipeline']), (COMMIT, index, 'Pipeline_165'))
        self.assertEqual([call.args[:2] for call in connection.request.call_args_list], [
            ('GET', f'/{REPOSITORY}/{COMMIT}/index.json'),
            ('GET', f'/{REPOSITORY}/{workflow_commit}/workflow.json')])
        sleep.assert_not_called()


class PinnedRunManifestTests(unittest.TestCase):
    def store(self):
        store = object.__new__(CohortVersions)
        store.repository, store._token = REPOSITORY, 'fixture'
        store.quota_metadata_fallback = True
        store._api = Mock(side_effect=[dict(sha=COMMIT, tree=dict(sha=TREE)),
            dict(sha=TREE, tree=[dict(path='run.json', type='blob', sha=BLOB, size=len(DATA))])])
        return store

    def test_opted_in_manifest_prefers_authenticated_exact_commit_raw(self):
        store = self.store()
        connection = Mock()
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.return_value = DATA
        with (patch('daqr.config.github_metadata.HTTPSConnection', return_value=connection),
              patch('cohort_versions._read_response') as rest):
            self.assertEqual(store._read_run_manifest(COMMIT), json.loads(DATA))
        self.assertEqual(store._api.call_count, 2)
        self.assertEqual(connection.request.call_args.args[:2], ('GET', f'/{REPOSITORY}/{COMMIT}/run.json'))
        rest.assert_not_called()

    def test_raw_unavailable_keeps_existing_rest_wait_path(self):
        store = self.store()
        with (patch('cohort_versions.read_raw_metadata', side_effect=OSError('unavailable')),
              patch('cohort_versions._read_response', return_value=json.loads(DATA)) as rest):
            self.assertEqual(store._read_run_manifest(COMMIT), json.loads(DATA))
        self.assertTrue(rest.call_args.args[0].full_url.endswith('/git/blobs/' + BLOB))

    def test_changed_raw_manifest_is_never_accepted(self):
        connection = Mock()
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.return_value = DATA.replace(b'S1T', b'S2T')
        with (patch('daqr.config.github_metadata.HTTPSConnection', return_value=connection),
              patch('cohort_versions._read_response') as rest):
            with self.assertRaisesRegex(ValueError, 'pinned Git blob'):
                self.store()._read_run_manifest(COMMIT)
        rest.assert_not_called()
