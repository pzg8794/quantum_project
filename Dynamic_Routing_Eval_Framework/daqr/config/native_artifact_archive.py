"""Pipeline-bound archival of closed native outputs before local eviction."""
import argparse
import base64
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

from .pipeline_backup_index import GitHubBackupIndexStore
from .pipeline_storage import validate_storage


def content_digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_native_archive(path, manifest):
    expected = manifest['files']
    observed = set()
    with tarfile.open(path, mode='r|gz') as archive:
        for member in archive:
            name = PurePosixPath(member.name)
            if name.is_absolute() or '..' in name.parts or name.parts[0] != manifest['set']:
                raise ValueError('Archive path escapes its native set')
            if member.isdir():
                continue
            relative = str(PurePosixPath(*name.parts[1:]))
            if not member.isfile() or relative in observed or relative not in expected:
                raise ValueError('Unexpected, linked or duplicate native artifact')
            entry = expected[relative]
            stream = archive.extractfile(member)
            if member.size != entry['bytes'] or hashlib.file_digest(stream, 'sha256').hexdigest() != entry['sha256']:
                raise ValueError('Native archive differs from its source snapshot')
            observed.add(relative)
    if observed != set(expected):
        raise ValueError('Native archive does not contain every source artifact')
    return dict(sha256=content_digest(path), bytes=Path(path).stat().st_size)


class DigestSink:
    def __init__(self):
        self.digest = hashlib.sha256()
        self.size = 0

    def write(self, content):
        self.digest.update(content)
        self.size += len(content)
        return len(content)


class NativeArtifactArchive:
    def __init__(self, service, storage, execution, *, store=None):
        self.storage = validate_storage(storage)
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', execution):
            raise ValueError('Exact registered native execution required')
        self.service, self.execution = service, execution
        self.store = store or GitHubBackupIndexStore()

    def folder(self, name, parent):
        response = self.service.files().list(q=f"name='{name}' and '{parent}' in parents and trashed=false",
            spaces='drive', supportsAllDrives=True, includeItemsFromAllDrives=True,
            fields='files(id,mimeType,driveId)').execute()
        matches = response.get('files', [])
        if len(matches) > 1 or any(item['mimeType'] != 'application/vnd.google-apps.folder'
                                   or item['driveId'] != self.storage['driveId'] for item in matches):
            raise ValueError('Assigned archive folder is ambiguous or belongs to another Drive')
        if matches:
            return matches[0]['id']
        created = self.service.files().create(body=dict(name=name, parents=[parent],
            mimeType='application/vnd.google-apps.folder'), supportsAllDrives=True, fields='id,driveId').execute()
        if created.get('driveId') != self.storage['driveId']:
            raise ValueError('Archive folder escaped its assigned Drive')
        return created['id']

    def verify_download(self, identity, checksum, length):
        from googleapiclient.http import MediaIoBaseDownload
        sink = DigestSink()
        downloader = MediaIoBaseDownload(sink, self.service.files().get_media(
            fileId=identity, supportsAllDrives=True), chunksize=8 * 1024**2)
        done = False
        while not done:
            _, done = downloader.next_chunk(num_retries=3)
            if sink.size > length:
                raise ValueError('Drive readback exceeded its verified artifact size')
        if sink.size != length or sink.digest.hexdigest() != checksum:
            raise ValueError('Drive full-byte readback differs from native artifact')

    def upload(self, path, name, parent):
        from googleapiclient.http import MediaFileUpload
        checksum, length = content_digest(path), Path(path).stat().st_size
        found = self.service.files().list(q=f"name='{name}' and '{parent}' in parents and trashed=false",
            supportsAllDrives=True, includeItemsFromAllDrives=True,
            fields='files(id,driveId,parents,size,sha256Checksum)').execute().get('files', [])
        if len(found) > 1:
            raise ValueError('Duplicate immutable archive object')
        if found:
            metadata = found[0]
        else:
            request = self.service.files().create(body=dict(name=name, parents=[parent]),
                media_body=MediaFileUpload(str(path), resumable=True, chunksize=8 * 1024**2),
                supportsAllDrives=True, fields='id,driveId,parents,size,sha256Checksum')
            metadata = None
            while metadata is None:
                _, metadata = request.next_chunk(num_retries=3)
        if (metadata.get('driveId') != self.storage['driveId'] or metadata.get('parents') != [parent]
                or int(metadata.get('size', -1)) != length or metadata.get('sha256Checksum') != checksum):
            raise ValueError('Drive object does not match the assigned immutable artifact')
        self.verify_download(metadata['id'], checksum, length)
        return dict(provider='gdrive', provider_id=metadata['id'], drive_root_id=self.storage['driveId'],
                    parents=[parent], content_sha256=checksum, byte_length=length, original_filename=name)

    def publish_git(self, relative, receipt):
        prefix = 'Pipeline_' + self.storage['pipelineId'] + '/' + relative + '/'
        documents = {prefix + 'publication.json': json.dumps(receipt, sort_keys=True, indent=2) + '\n',
                     prefix + 'backup_index.json': json.dumps({reference['original_filename']:
                         'gdrive://' + self.storage['driveId'] + '/' + relative + '/' + reference['original_filename']
                         for reference in (receipt['archive'], receipt['manifest'])}, sort_keys=True) + '\n'}
        commit = self.publish_documents(documents)
        return dict(repository=self.store.repository, commit=commit, path=prefix + 'publication.json')

    def publish_documents(self, documents):
        prefix = 'Pipeline_' + self.storage['pipelineId'] + '/'
        if any(not path.startswith(prefix) or '..' in PurePosixPath(path).parts for path in documents):
            raise ValueError('Publication documents escape their assigned pipeline')
        for attempt in range(3):
            snapshot = self.store.snapshot(self.storage['pipelineId'], read_indexes=False)
            self.store.verify_binding(self.storage, snapshot)
            tree = self.store.api('git/trees', dict(base_tree=snapshot['root'], tree=[
                dict(path=path, mode='100644', type='blob', content=content) for path, content in documents.items()]))
            commit = self.store.api('git/commits', dict(message='Archive verified closed native artifacts for pipeline '
                + self.storage['pipelineId'], tree=tree['sha'], parents=[snapshot['head']]))
            try:
                self.store.api('git/refs/heads/main', dict(sha=commit['sha'], force=False), method='PATCH')
            except Exception:
                if attempt == 2:
                    raise
                continue
            for path, content in documents.items():
                result = self.store.api('contents/' + path + '?ref=' + commit['sha'])
                if base64.b64decode(result['content']).decode() != content:
                    raise ValueError('Immutable Git publication readback differs')
            return commit['sha']

    def retry_git(self, receipt):
        if (receipt.get('pipeline') != 'Pipeline_' + self.storage['pipelineId']
                or receipt.get('execution') != self.execution or not receipt.get('driveVerified')
                or receipt['archive'].get('drive_root_id') != self.storage['driveId']
                or receipt['manifest'].get('drive_root_id') != self.storage['driveId']):
            raise ValueError('Pending archive belongs to another execution or Drive')
        relative = '/'.join(('quantum_data_lake', 'retained_artifacts', self.execution,
                             receipt['set'], receipt['archive']['content_sha256']))
        published = {key: value for key, value in receipt.items() if key not in ('gitPending', 'git', 'files', 'cleanup')}
        published['git'] = self.publish_git(relative, published)
        return {**receipt, 'git': published['git'], 'gitPending': None}

    def publish_recovery_proof(self, receipt, output):
        if (receipt.get('pipeline') != 'Pipeline_' + self.storage['pipelineId']
                or receipt.get('execution') != self.execution or not receipt.get('driveVerified')
                or receipt['archive'].get('drive_root_id') != self.storage['driveId']
                or receipt['manifest'].get('drive_root_id') != self.storage['driveId']):
            raise ValueError('Recovery proof belongs to another assigned archive')
        files = {name: dict(bytes=entry['bytes'], sha256=entry['sha256'])
                 for name, entry in receipt['files'].items()}
        checksum = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        manifest = dict(root=receipt['sourceRoot'], set=receipt['set'], files=files,
                        pipeline=receipt['pipeline'], execution=self.execution,
                        storage=self.storage, snapshotSha256=checksum)
        path = Path(output).with_suffix('.manifest.json')
        path.write_text(json.dumps(manifest, sort_keys=True))
        self.verify_download(receipt['archive']['provider_id'], receipt['archive']['content_sha256'],
                             receipt['archive']['byte_length'])
        reference = self.upload(path, content_digest(path) + '-manifest.json', receipt['manifest']['parents'][0])
        proof = {key: value for key, value in receipt.items() if key not in ('files', 'cleanup', 'git', 'gitPending')}
        proof.update(snapshotSha256=checksum, manifest=reference, originalManifest=receipt['manifest'],
                     originalPublication=receipt.get('git'))
        relative = '/'.join(('quantum_data_lake', 'retained_artifacts', self.execution,
                             receipt['set'], receipt['archive']['content_sha256']))
        proof['git'] = self.publish_git(relative, proof)
        proof['files'] = files
        Path(output).write_text(json.dumps(proof, sort_keys=True))
        path.unlink()
        return proof

    def publish_drive(self, archive, manifest, output):
        if (manifest.get('pipeline') != 'Pipeline_' + self.storage['pipelineId']
                or manifest.get('execution') != self.execution
                or not re.fullmatch(r'C[123]-(Default|Dynamic|Random|ThompsonSampling)-Tb?-s(1|1_5|2)-10', manifest['set'])):
            raise ValueError('Native artifact scope differs from its assigned execution')
        details = verify_native_archive(archive, manifest)
        relative = '/'.join(('quantum_data_lake', 'retained_artifacts', self.execution,
                             manifest['set'], details['sha256']))
        parent = self.storage['driveId']
        for component in relative.split('/'):
            parent = self.folder(component, parent)
        archive_name = details['sha256'] + '-' + manifest['set'] + '.tar.gz'
        archive_ref = self.upload(archive, archive_name, parent)
        manifest_path = Path(output).with_suffix('.manifest.json')
        manifest_path.write_text(json.dumps(manifest, sort_keys=True))
        manifest_ref = self.upload(manifest_path, content_digest(manifest_path) + '-manifest.json', parent)
        receipt = dict(schema='native-artifact-archive/v1', pipeline=manifest['pipeline'],
                       execution=self.execution, set=manifest['set'], sourceRoot=manifest['root'],
                       snapshotSha256=manifest['snapshotSha256'], archive=archive_ref, manifest=manifest_ref,
                       driveVerified=True, sourceBytes=sum(entry['bytes'] for entry in manifest['files'].values()))
        Path(output).write_text(json.dumps(receipt, sort_keys=True))
        return receipt

    def publish(self, archive, manifest, output):
        receipt = self.publish_drive(archive, manifest, output)
        relative = '/'.join(('quantum_data_lake', 'retained_artifacts', self.execution,
                             receipt['set'], receipt['archive']['content_sha256']))
        try:
            receipt['git'] = self.publish_git(relative, receipt)
        except Exception as error:
            receipt['gitPending'] = type(error).__name__ + ': ' + str(error)
        Path(output).write_text(json.dumps(receipt, sort_keys=True))
        return receipt

    def queue_publication(self, scheduler, archive, manifest, output):
        from .publication_retry import retryable_publication_error

        key = '/'.join((manifest['pipeline'], self.execution, manifest['set'], content_digest(archive)))

        def publish_git():
            receipt = self.retry_git(json.loads(Path(output).read_bytes()))
            pending = Path(output).with_suffix('.pending.json')
            pending.write_text(json.dumps(receipt, sort_keys=True))
            pending.replace(output)

        def publish_drive():
            receipt = self.publish_drive(archive, manifest, output)
            receipt['gitPending'] = 'queued'
            Path(output).write_text(json.dumps(receipt, sort_keys=True))
            if not scheduler.submit('git', key, publish_git, retryable_publication_error):
                raise RuntimeError('Verified Drive receipt retained; Git publication queue pending')

        if not scheduler.submit('drive', key, publish_drive, retryable_publication_error):
            raise RuntimeError('Native archive retained; Drive publication queue pending')
        return key


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('archive', type=Path)
    parser.add_argument('receipt', type=Path)
    parser.add_argument('--credentials', type=Path, required=True)
    args = parser.parse_args()
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    manifest = json.loads(args.manifest.read_text())
    credentials = service_account.Credentials.from_service_account_file(str(args.credentials),
        scopes=['https://www.googleapis.com/auth/drive'])
    service = build('drive', 'v3', credentials=credentials, cache_discovery=False)
    publisher = NativeArtifactArchive(service, manifest['storage'], manifest['execution'])
    from .publication_retry import PublicationRetryScheduler
    scheduler = PublicationRetryScheduler()
    try:
        key = publisher.queue_publication(scheduler, args.archive, manifest, args.receipt)
        scheduler.drain()
        states = [scheduler.status(provider, key) for provider in ('drive', 'git')]
        if any(state and state['state'] != 'succeeded' for state in states):
            raise RuntimeError('Native archive publication pending; source files retained')
        receipt = json.loads(args.receipt.read_bytes())
    finally:
        scheduler.close(drain=False)
    print(json.dumps({key: receipt.get(key) for key in ('pipeline', 'set', 'sourceBytes', 'driveVerified', 'git', 'gitPending')}), flush=True)


if __name__ == '__main__':
    main()
