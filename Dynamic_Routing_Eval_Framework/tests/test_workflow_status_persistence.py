import hashlib
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from daqr.config.gd_backup_manager import GoogleDriveBackupManager


class PersistenceTests(unittest.TestCase):
    def test_status_identity_cached_and_smaller_changes_still_update(self):
        with tempfile.TemporaryDirectory(prefix='tae-upload-') as directory:
            path = Path(directory) / 'status.json'
            path.write_text('{"state":"running"}')
            digest = hashlib.md5(path.read_bytes()).hexdigest()
            drive = Mock()
            drive.files.return_value.list.return_value.execute.return_value = dict(files=[])
            drive.files.return_value.create.return_value.execute.return_value = dict(id='status-id', md5Checksum=digest)
            manager = SimpleNamespace(pipeline_storage={'pipelineId': '157'}, remote_available=True,
                drive=drive, drive_folder_id='pipeline-drive', _ensure_drive_folder=Mock(return_value='folder'))
            receipt = GoogleDriveBackupManager.upload_workflow_status(manager, path)
            self.assertEqual(receipt['fileId'], 'status-id')
            calls = len(drive.mock_calls)
            self.assertEqual(GoogleDriveBackupManager.upload_workflow_status(manager, path), receipt)
            self.assertEqual(len(drive.mock_calls), calls)
            path.write_text('{}')
            digest = hashlib.md5(path.read_bytes()).hexdigest()
            drive.files.return_value.update.return_value.execute.return_value = dict(id='status-id', md5Checksum=digest)
            GoogleDriveBackupManager.upload_workflow_status(manager, path)
            self.assertEqual(manager._workflow_status_receipt['md5'], digest)
            manager._ensure_drive_folder.assert_called_once()
            drive.files.return_value.list.assert_called_once()

    def test_wrong_checksum_does_not_register_receipt(self):
        with tempfile.TemporaryDirectory(prefix='tae-upload-') as directory:
            path = Path(directory) / 'status.json'
            path.write_text('{}')
            drive = Mock()
            drive.files.return_value.list.return_value.execute.return_value = dict(files=[])
            drive.files.return_value.create.return_value.execute.return_value = dict(id='wrong', md5Checksum='wrong')
            manager = SimpleNamespace(pipeline_storage={'pipelineId': '157'}, remote_available=True,
                drive=drive, drive_folder_id='pipeline-drive', _ensure_drive_folder=Mock(return_value='folder'))
            with self.assertRaises(RuntimeError):
                GoogleDriveBackupManager.upload_workflow_status(manager, path)
            self.assertFalse(hasattr(manager, '_workflow_status_receipt'))
