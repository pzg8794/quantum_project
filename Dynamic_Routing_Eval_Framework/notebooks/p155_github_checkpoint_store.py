import base64
import errno
import hashlib
import json
import re
import socket
import subprocess
from http.client import IncompleteRead, RemoteDisconnected
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from daqr.config.github_metadata import primary_quota_exhausted, read_github_metadata
from daqr.config.pipeline_backup_index import wait_for_github


def retryable_github_error(error):
    if isinstance(error, HTTPError):
        return error.code in (500, 502, 503, 504)
    if isinstance(error, URLError):
        error = error.reason
    if isinstance(error, socket.gaierror):
        return error.errno in (socket.EAI_AGAIN, socket.EAI_NONAME,
                               getattr(socket, 'EAI_NODATA', socket.EAI_NONAME))
    return (isinstance(error, (ConnectionError, TimeoutError, IncompleteRead, RemoteDisconnected))
            or isinstance(error, OSError) and error.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH,
                                                               errno.ENETDOWN, errno.ETIMEDOUT))


def _read_response(request, timeout, decode):
    for attempt in range(3):
        try:
            with urlopen(request, timeout=timeout) as response:
                return decode(response)
        except (OSError, IncompleteRead) as error:
            if not retryable_github_error(error) or attempt == 2:
                raise
            if isinstance(error, HTTPError):
                error.close()
        sleep(2 ** attempt)


class GitHubCheckpointStore:
    shared_repository = 'pzg8794/tae-cohort-checkpoints'
    cohorts = ('S1T', 'S1.5T', 'S2T', 'S1Tb', 'S1.5Tb', 'S2Tb')
    empty_tree_sha = '4b825dc642cb6eb9a060e54bf8d69288fbee4904'

    def __getstate__(self):
        raise TypeError('Authenticated checkpoint clients must not be serialized')

    def __init__(self, repository, *, wait_for_quota=False, quota_metadata_fallback=False):
        self.repository = repository
        self.wait_for_quota = wait_for_quota
        self.quota_metadata_fallback = quota_metadata_fallback
        self._token = subprocess.check_output(['gh', 'auth', 'token'], text=True, timeout=15).strip()
        if not self._api('')['private']:
            raise ValueError('Checkpoint repository must be private')

    def _api(self, path, *, payload=None, method=None):
        request = Request(
            'https://api.github.com/repos/' + self.repository + path,
            data=None if payload is None else json.dumps(payload).encode(),
            method=method,
            headers={'Authorization': 'Bearer ' + self._token,
                     'Accept': 'application/vnd.github+json',
                     'Content-Type': 'application/json'})
        def decode(response):
            return None if response.status == 204 else json.load(response)

        def fetch():
            if request.get_method() == 'GET':
                try:
                    return _read_response(request, 60, decode)
                except HTTPError as error:
                    if (getattr(self, 'quota_metadata_fallback', False) and payload is None
                            and primary_quota_exhausted(error.code, error.headers)):
                        try:
                            if not hasattr(self, '_quota_metadata_context'):
                                self._quota_metadata_context = {}
                            return read_github_metadata(self.repository, path, token=self._token,
                                                        context=self._quota_metadata_context)
                        except Exception:
                            pass
                    raise
            with urlopen(request, timeout=60) as response:
                return decode(response)
        return self._with_quota_wait(fetch)

    def _with_quota_wait(self, operation, *args):
        if getattr(self, 'wait_for_quota', False):
            return wait_for_github(operation, *args)
        return operation(*args)

    def branch_commit(self, cohort, *, create=False):
        if cohort not in self.cohorts:
            raise ValueError('Unknown cohort')
        branch = 'cohort/' + cohort
        branches = {item['name']: item['commit']['sha']
                    for item in self._api('/branches?per_page=100')}
        if branch in branches:
            return branches[branch]
        if not create:
            raise LookupError('Cohort branch is not provisioned: ' + branch)
        return self._api('/git/refs', payload={'ref': 'refs/heads/' + branch,
                                              'sha': branches['main']})['object']['sha']

    def read(self, commit, path, length, sha256):
        url = ('https://api.github.com/repos/' + self.repository + '/contents/'
               + quote(path) + '?ref=' + quote(commit))
        request = Request(url, headers={'Authorization': 'Bearer ' + self._token,
                                        'Accept': 'application/vnd.github.raw+json'})
        data = self._with_quota_wait(_read_response, request, 90, lambda response: response.read(length + 1))
        if len(data) != length or hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError('Checkpoint content differs: ' + path)
        return data

    def manifest(self, cohort, commit):
        entry = self._api('/contents/drive-checkpoints.json?ref=' + quote(commit))
        document = json.loads(base64.b64decode(entry['content']))
        if document['cohort'] != cohort:
            raise ValueError('Checkpoint manifest belongs to a different cohort')
        return document['checkpoints']

    def pipeline_cohorts(self, pipeline_key, execution_id):
        entry = self._api('/contents/index.json?ref=main')
        index = json.loads(base64.b64decode(entry['content']))
        version = index['pipelines'][pipeline_key]
        if version['execution'] != execution_id:
            raise ValueError('Wrong pipeline execution')
        for cohort, reference in version['cohorts'].items():
            if (cohort not in self.cohorts or reference['branch'] != 'cohort/' + cohort
                    or not re.fullmatch('[0-9a-f]{40}', reference['commit'])):
                raise ValueError('Invalid pinned cohort reference')
        return version['cohorts']

    def stage(self, commit, entry, directory):
        path = directory / entry['path'].rsplit('/', 1)[-1]
        data = self.read(commit, entry['path'], entry['size'], entry['sha256'])
        with path.open('xb') as stream:
            stream.write(data)
        return path

    def stage_model_states(self, commit, entries, directory):
        by_filename = {}
        for entry in entries:
            if not entry['path'].startswith('quantum_data_lake/model_state/'):
                raise ValueError('Expected an original model-state path')
            filename = entry['path'].rsplit('/', 1)[-1]
            if filename in by_filename:
                raise ValueError('Select an exact saved model version: ' + filename)
            by_filename[filename] = entry
        return {filename: str(self.stage(commit, entry, directory))
                for filename, entry in by_filename.items()}

    def open_cohort(self, cohort, directory, *, create=False):
        commit = self.branch_commit(cohort, create=create)
        return self.open_cohort_version(cohort, commit, directory)

    def open_cohort_version(self, cohort, commit, directory):
        tree_sha = self._api('/git/commits/' + quote(commit))['tree']['sha']
        entries = [] if tree_sha == self.empty_tree_sha else self.manifest(cohort, commit)
        cache = directory / cohort
        cache.mkdir(exist_ok=True)
        return CohortCheckpointSearch(self, commit, entries, cache)


class CohortCheckpointSearch:
    def __init__(self, store, commit, entries, directory):
        self.store = store
        self.commit = commit
        self.directory = directory
        self.entries = {}
        self.git_backup_registry = {'framework_state': {}, 'model_state': {}}
        self.staged = {}
        for entry in entries:
            parts = entry['path'].split('/')
            if (len(parts) != 4 or parts[0] != 'quantum_data_lake'
                    or parts[1] not in ('framework_state', 'model_state')
                    or any(part in ('', '.', '..') for part in parts)):
                raise ValueError('Unexpected checkpoint path')
            self.entries.setdefault((parts[1], parts[-1]), []).append(entry)
            self.git_backup_registry[parts[1]][parts[-1]] = self.entries[(parts[1], parts[-1])]

    def lookup(self, component, filename):
        key = (component, filename)
        matches = self.entries.get(key, [])
        if not matches:
            return None
        if len({(entry['size'], entry['sha256']) for entry in matches}) != 1:
            raise ValueError('Multiple checkpoint versions; select an exact saved path: ' + filename)
        if key not in self.staged:
            directory = self.directory / component
            directory.mkdir(exist_ok=True)
            self.staged[key] = self.store.stage(self.commit, matches[0], directory)
        return str(self.staged[key])

    def runner_alternatives(self, filename, suffix):
        allocation = r"_\(\d+_\d+_\d+_\d+\)"
        def normalize(name):
            return re.sub(allocation + r"|\s+", "", name)
        alternatives = {}
        for component, candidate in self.entries:
            if component != 'framework_state' or candidate == filename:
                continue
            if not re.search(allocation + r"\.pkl$", candidate) or (suffix and suffix not in candidate):
                continue
            name = normalize(candidate)
            if suffix:
                name = name.replace(f'_{suffix}', '')
            if name == normalize(filename):
                alternatives[candidate] = self.lookup(component, candidate)
        return alternatives
