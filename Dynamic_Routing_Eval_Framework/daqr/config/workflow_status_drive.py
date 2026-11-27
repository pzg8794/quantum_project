"""Sparse workflow-status backup through the existing Shared Drive client."""
import hashlib
import io
import json
import re
from uuid import NAMESPACE_URL, uuid5

from googleapiclient.http import MediaIoBaseUpload


class WorkflowStatusDrive:
    name = 'TAE Cohort and Workflow Status'
    folders = ('quantum_data_lake', 'framework_state', 'workflow_status')
    folder_mime = 'application/vnd.google-apps.folder'
    max_bytes = 64 * 1024

    @classmethod
    def _find(cls, service):
        matches, token = [], None
        while True:
            page = service.drives().list(q='hidden = false', pageToken=token,
                fields='nextPageToken,drives(id,name)', pageSize=100).execute()
            matches.extend(drive['id'] for drive in page.get('drives', []) if drive['name'] == cls.name)
            token = page.get('nextPageToken')
            if not token:
                return matches

    @classmethod
    def provision(cls, service):
        matches = cls._find(service)
        if len(matches) > 1:
            raise ValueError('Ambiguous TAE status Shared Drive')
        if not matches:
            request = str(uuid5(NAMESPACE_URL, 'https://github.com/pzg8794/TAE_Workflow/status-fallback'))
            created = service.drives().create(requestId=request, body={'name': cls.name},
                                              fields='id,name').execute()
            if service.drives().get(driveId=created['id'], fields='id,name').execute().get('name') != cls.name:
                raise ValueError('Created TAE status Shared Drive identity differs')
        return cls(service)

    def __init__(self, service=None):
        if service is None:
            from .gd_backup_manager import GoogleDriveBackupManager
            service = GoogleDriveBackupManager.pipeline_creation_drive_service()
        self.service = service
        matches = self._find(service)
        if len(matches) != 1:
            raise LookupError('Exactly one private TAE status Shared Drive must be configured')
        self.drive_id = matches[0]

    def _files(self, query, **options):
        return self.service.files().list(q=query + ' and trashed=false', corpora='drive',
            driveId=self.drive_id, supportsAllDrives=True, includeItemsFromAllDrives=True,
            fields='nextPageToken,files(id,name,md5Checksum,size)', **options).execute()

    def _folder(self, *, create):
        parent = self.drive_id
        for name in self.folders:
            query = f"name='{name}' and mimeType='{self.folder_mime}' and '{parent}' in parents"
            result = self._files(query, pageSize=10)
            files = result.get('files', [])
            if len(files) > 1 or result.get('nextPageToken'):
                raise ValueError('Ambiguous TAE status folder')
            if files:
                parent = files[0]['id']
            elif not create:
                return None
            else:
                parent = self.service.files().create(
                    body=dict(name=name, mimeType=self.folder_mime, parents=[parent]),
                    supportsAllDrives=True, fields='id').execute()['id']
        return parent

    @staticmethod
    def _identity(pipeline, execution):
        if not re.fullmatch(r'Pipeline_[1-9][0-9]*', pipeline) or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', execution):
            raise ValueError('Exact pipeline and execution required for status backup')

    @classmethod
    def _validate(cls, event):
        cls._identity(event['pipeline'], event['execution'])
        if (set(event) - {'pipeline', 'execution', 'sequence', 'runner', 'heartbeatKey', 'updated',
                           'heartbeatTimeout', 'cohorts', 'allocator', 'cohort', 'state', 'phase', 'reporting'}
                or not re.fullmatch(r'[a-f0-9]{32}', event['runner'])
                or event['heartbeatKey'] != f"{event['pipeline']}/{event['runner']}"
                or type(event['sequence']) is not int or event['sequence'] <= 0
                or event['state'] not in ('running', 'stopped', 'done')
                or event.get('reporting') != 'cohort-boundary'):
            raise ValueError('Exact keyed cohort-boundary report required')
        for allocator, cohort, state in event['cohorts']:
            if (not re.fullmatch(r'[A-Za-z0-9_-]+', allocator)
                    or not re.fullmatch(r'S(?:1|1\.5|2)Tb?', cohort)
                    or state not in ('running', 'stopped', 'done')):
                raise ValueError('Invalid cohort status delta')
        if (not re.fullmatch(r'[A-Za-z0-9_-]+', event['allocator'])
                or not re.fullmatch(r'S(?:1|1\.5|2)Tb?', event['cohort'])):
            raise ValueError('Invalid status cursor')

    def save(self, event):
        self._validate(event)
        body = json.dumps(event, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if len(body) > self.max_bytes:
            raise ValueError('Status backup exceeds its metadata budget')
        pipeline, execution, runner = (event[key] for key in ('pipeline', 'execution', 'runner'))
        folder = self._folder(create=True)
        name = f'{pipeline}--{execution}--{runner}.json'
        matches = self._files(f"name='{name}' and '{folder}' in parents", pageSize=10)
        files = matches.get('files', [])
        if len(files) > 1 or matches.get('nextPageToken'):
            raise ValueError('Ambiguous TAE status backup identity')
        media = MediaIoBaseUpload(io.BytesIO(body), 'application/json')
        request = self.service.files()
        options = dict(media_body=media, supportsAllDrives=True, fields='id,md5Checksum')
        if files:
            receipt = request.update(fileId=files[0]['id'], **options).execute()
        else:
            receipt = request.create(body=dict(name=name, parents=[folder],
                appProperties=dict(pipeline=pipeline, execution=execution)), **options).execute()
        if receipt.get('md5Checksum') != hashlib.md5(body).hexdigest():
            raise ValueError('Drive status backup checksum differs')
        return receipt['id']

    def latest(self, pipeline, execution):
        self._identity(pipeline, execution)
        folder = self._folder(create=False)
        if folder is None:
            return None
        query = (f"'{folder}' in parents and appProperties has {{key='pipeline' and value='{pipeline}'}}"
                 f" and appProperties has {{key='execution' and value='{execution}'}}")
        result = self._files(query, orderBy='modifiedTime desc', pageSize=1)
        files = result.get('files', [])
        if not files:
            return None
        latest = files[0]
        if not 0 < int(latest.get('size', 0)) <= self.max_bytes:
            raise ValueError('Drive status backup size differs')
        body = self.service.files().get_media(fileId=latest['id'], supportsAllDrives=True).execute()
        if len(body) != int(latest['size']) or hashlib.md5(body).hexdigest() != latest.get('md5Checksum'):
            raise ValueError('Drive status backup did not verify')
        event = json.loads(body)
        self._validate(event)
        if (event['pipeline'], event['execution']) != (pipeline, execution):
            raise ValueError('Drive status belongs to another execution')
        return event
