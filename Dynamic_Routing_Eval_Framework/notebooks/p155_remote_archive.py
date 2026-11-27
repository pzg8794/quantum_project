"""Pipeline 155 temporary checkpoint staging with verified remote handoff."""
import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import copy
from functools import partial
import os
from pathlib import Path
import pickle
import shutil
import tempfile
import time

from daqr.config.experiment_reservations import claim_experiment, release_experiment


def _notice(message):
    try:
        print(message, flush=True)
    except Exception:
        pass


def report_optional(label, operation, *args, **kwargs):
    if operation is None:
        return None
    try:
        return operation(*args, **kwargs)
    except Exception as error:
        _notice(f'{label}: {error.__cause__ or error}')


def require_saved_drive(drive):
    if drive is None:
        raise OSError('Saved artifact requires Drive access; dependent work left pending')
    return drive


class CheckpointPublisher:
    def __init__(self, root, *, limit=2, reserve_bytes=2 * 1024**3):
        if limit < 1 or reserve_bytes < 0:
            raise ValueError('Positive queue limit and nonnegative disk reserve required')
        self.root = Path(root)
        self.outbox = self.root / '.checkpoint-outbox'
        self.outbox.mkdir(mode=0o700, exist_ok=True)
        if self.outbox.is_symlink() or any(self.outbox.iterdir()):
            raise RuntimeError('Backup pending: previous checkpoint batches retained in outbox')
        self.limit, self.reserve_bytes = limit, reserve_bytes
        self.headroom = 0
        self.jobs = []
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='p155-backup')

    def _reap(self):
        self.jobs[:] = [job for job in self.jobs if not job.done() or job.exception() is not None]

    def admit(self):
        while True:
            self._reap()
            enough_space = shutil.disk_usage(self.root).free >= self.reserve_bytes + self.headroom
            if len(self.jobs) < self.limit and enough_space:
                return
            pending = next((job for job in self.jobs if not job.done()), None)
            if pending is None:
                raise RuntimeError('Backup pending: queue or staging disk limit reached')
            try:
                pending.result()
            except Exception:
                pass

    def submit(self, key, paths, operation):
        batch = Path(tempfile.mkdtemp(prefix=key.replace('/', '-') + '-', dir=self.outbox))
        moved = {}
        try:
            for path in paths:
                destination = batch / path.parent.parent.name / path.name
                destination.parent.mkdir(exist_ok=True)
                os.replace(path, destination)
                moved[path] = destination
            self.headroom = max(self.headroom, sum(path.stat().st_size for path in moved.values()))
            self.jobs.append(self.executor.submit(self._publish, batch, moved, operation))
        except Exception:
            (self.root / '.backup-pending').touch(exist_ok=True)
            raise

    def _publish(self, batch, moved, operation):
        try:
            complete = operation(moved)
            if complete is False:
                (self.root / '.backup-pending').touch(exist_ok=True)
                return
            for directory in {path.parent for path in moved.values()}:
                directory.rmdir()
            batch.rmdir()
        except Exception as error:
            report_optional('Backup pending marker', (self.root / '.backup-pending').touch, exist_ok=True)
            _notice(f'Backup pending: {error.__cause__ or error}')

    def close(self):
        self.executor.shutdown(wait=True)
        self._reap()
        return not self.jobs and not (self.root / '.backup-pending').exists()


class ExperimentArchive:
    def __init__(self, config, run, cache, legacy_search=None, *, sleep=time.sleep,
                 publisher=None, drive_factory=None):
        self.config, self.run, self.cache = config, run, cache
        self.manager = config.backup_mgr
        self.root = Path(config.dir).resolve(strict=True)
        self.legacy_search, self.sleep = legacy_search, sleep
        self.publisher, self.drive_factory = publisher, drive_factory
        self.remote_manager = None
        self._experiment_reservations = {}
        self.backup_pending = False
        self.verified_checkpoints = set()

    def key(self, position):
        return f'{self.config.allocator}/{self.config.attack_type}/{position}'

    def _release_experiment(self, key):
        reservation = self._experiment_reservations.pop(key, None)
        if reservation:
            try:
                release_experiment(self.run.store, reservation)
            except Exception as error:
                _notice(f'{key}: experiment reservation cleanup pending — {error}')

    def _restored_experiment(self, key, position, frames):
        snapshot = self.run.store.open_published(**self.run.identity)
        record = snapshot.experiments.get(key)
        current = self.run.experiments[key]
        if record is None or any(record.get(field) != current.get(field) for field in ('state', 'recoveredState')):
            raise RuntimeError('Latest saved experiment is not pinned')
        if not record.get('state'):
            from evaluator_derived_results import read_completed_result

            cohort = self.run.identity['cohort']
            replay = 'Tb' if cohort.endswith('Tb') else 'T'
            return read_completed_result(snapshot, key, pipeline=record['source']['pipeline'],
                set_id=f'{self.config.allocator}:{replay}:{cohort[1:-len(replay)]}',
                threat=self.config.attack_type, position=position, frames=frames, models=self.config.models)
        saved = pickle.loads(snapshot.read(key, 'state'))
        outcomes = saved['results']
        if (saved.get('is_complete') is not True or saved.get('id') != position
                or saved.get('frames_count') != frames or set(outcomes) != set(self.config.models)
                or any(outcome.get('error') or outcome.get('frames_count') != frames
                       or 'final_reward' not in outcome for outcome in outcomes.values())):
            raise ValueError('Pinned runner does not match the experiment schedule and model roster')
        return dict(results=outcomes, exp_id=position, winner=saved.get('winner'))

    @contextmanager
    def experiment_scope(self, position, frames):
        key = self.key(position)
        try:
            reservation = claim_experiment(self.run.store, self.run.identity, key, self.run.head)
        except Exception as error:
            _notice(f'{key}: Git experiment reservation pending — {error}; moving to the next experiment')
            yield None
            return
        if reservation is None:
            _notice(f'{key}: already running or awaiting its checkpoint; moving to the next experiment')
            yield None
            return
        self._experiment_reservations[key] = reservation
        try:
            try:
                self.run.refresh()
                decision = self._restored_experiment(key, position, frames) if key in self.run.experiments else True
            except Exception as error:
                _notice(f'{key}: checkpoint verification pending — {error}; moving to the next experiment')
                decision = None
            if decision is not True:
                self._release_experiment(key)
            yield decision
        except Exception:
            self._release_experiment(key)
            raise

    def _publish_finished(self, key, checkpoint, **artifacts):
        operation = getattr(type(self.run), 'publish_finished', None)
        if operation is not None:
            return operation(self.run, key, checkpoint, **artifacts)
        self.run.save_finished(key, checkpoint, **artifacts)
        return self.run.publish()

    def select(self, position):
        key = self.key(position)
        self.manager.github_checkpoint_search = (
            self.run.checkpoint_search(key, self.cache) if key in self.run.experiments
            else self.legacy_search)

    def has_runner_checkpoint(self, position):
        loader = self.manager.github_checkpoint_search
        registry = getattr(loader, 'git_backup_registry', {})
        prefix = f'QuantumExperimentRunner_{position}_'
        attack = {'none': 'Baseline (None)_No', 'stochastic': 'Stochastic_Random',
                  'markov': 'Adversarial_Markov', 'adaptive': 'Adversarial_Adaptive',
                  'onlineadaptive': 'Adversarial_OnlineAdaptive'}.get(self.config.attack_type)
        return attack is not None and any(
            name.startswith(prefix) and f'-{self.config.allocator}_{attack}-' in name
            for name in registry.get('framework_state', {}))

    def _files(self, component):
        directory = self.root / component / self.config.day_str
        if directory.resolve() != directory:
            raise RuntimeError('Checkpoint staging must not traverse symbolic links')
        return {path: self._stamp(path) for path in directory.glob('*.pkl')
                if not path.is_symlink() and path.is_file()}

    @staticmethod
    def _stamp(path):
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    @staticmethod
    def _digest(path):
        with path.open('rb') as stream:
            return hashlib.file_digest(stream, 'sha256').hexdigest()

    def begin(self, position):
        if self.publisher is not None:
            self.publisher.admit()
        if self.key(position) in self.run.experiments:
            raise RuntimeError('Published experiment must be restored before execution')
        self.select(position)
        self.before = report_optional('Checkpoint staging inspection pending',
            lambda: {component: self._files(component) for component in ('framework_state', 'model_state')})

    def _drive_manager(self):
        if self.drive_factory is None:
            return self.manager
        if self.remote_manager is None:
            manager = copy(self.manager)
            manager.drive = self.drive_factory()
            manager.remote_available = manager.drive is not None
            if not manager.remote_available:
                raise RuntimeError('The bound evaluator Drive is unavailable')
            self.remote_manager = manager
        return self.remote_manager

    def _publish_drive(self, key, path, digest):
        from googleapiclient.http import MediaFileUpload
        manager = self._drive_manager()
        drive_id = self.config.pipeline_storage['driveId']
        if not manager.remote_available or manager.drive_folder_id != drive_id:
            raise RuntimeError('The bound evaluator Drive is unavailable')
        parent = drive_id
        for name in ('quantum_data_lake', 'framework_state', self.config.day_str,
                     self.run.identity['cohort'] + '-' + key.replace('/', '-')):
            parent = manager._ensure_drive_folder(name, parent)
            if not parent:
                raise RuntimeError('Drive evaluator destination unavailable')
        files = manager.drive.files()
        query = f"'{parent}' in parents and name = '{path.name}' and trashed = false"
        matches = files.list(q=query, corpora='drive', driveId=drive_id,
            supportsAllDrives=True, includeItemsFromAllDrives=True, fields='nextPageToken,files(id)').execute()
        if matches.get('nextPageToken') or len(matches.get('files', [])) > 1:
            raise RuntimeError('Ambiguous Drive evaluator checkpoint')
        existing = matches.get('files', [])
        if existing:
            file_id = existing[0]['id']
        else:
            file_id = files.create(body={'name': path.name, 'parents': [parent]},
                media_body=MediaFileUpload(str(path), resumable=True),
                supportsAllDrives=True, fields='id').execute()['id']
        reference = dict(fileId=file_id, driveId=drive_id, name=path.name,
                         size=path.stat().st_size, sha256=digest, parentId=parent)
        self._verify_drive(reference, manager)
        return reference

    def _verify_drive(self, reference, manager=None):
        remote = (manager or self.manager).drive.files().get(fileId=reference['fileId'], supportsAllDrives=True,
            fields='id,name,size,sha256Checksum,driveId,parents,trashed').execute()
        if (remote.get('driveId') != self.config.pipeline_storage['driveId']
                or remote.get('driveId') != reference['driveId']
                or remote.get('id') != reference['fileId'] or remote.get('name') != reference['name']
                or remote.get('parents') != [reference['parentId']] or remote.get('trashed') is not False
                or int(remote.get('size', -1)) != reference['size']
                or remote.get('sha256Checksum') != reference['sha256']):
            raise RuntimeError('Drive evaluator checksum or identity differs')

    def _retry(self, operation, label='Checkpoint handoff'):
        for attempt in range(1, 5):
            try:
                return operation()
            except Exception as error:
                if attempt == 4:
                    raise RuntimeError('Remote checkpoint handoff failed after three retries; staging retained') from error
                _notice(f'{label} attempt {attempt}/4 failed; retrying with staging intact.')
                self.sleep(2 ** attempt)

    def verify_saved(self, position):
        key = self.key(position)
        def verify():
            if self.publisher is None:
                self.run.publish()
            pinned = self.run.store.open_published(**self.run.identity)
            record = pinned.experiments[key]
            references = [record['state'], *record.get('models', {}).values()]
            for reference in references:
                if not reference['path'].startswith(f'experiments/{key}/'):
                    raise RuntimeError('Pinned checkpoint belongs to a different experiment')
                self.run.store.read(pinned.head, reference['path'], reference['size'], reference['sha256'])
            return pinned
        return self._retry(verify)

    def finish(self, position, results, evaluator_checkpoint):
        try:
            return self._finish(position, results, evaluator_checkpoint)
        except Exception as error:
            self.backup_pending = True
            _notice(f'{self.key(position)}: Backup pending — {error.__cause__ or error}; staging retained')

    def _finish(self, position, results, evaluator_checkpoint):
        expected = set(self.config.models)
        outcomes = results.get('results', {})
        if set(outcomes) != expected or any(outcome.get('error') or 'final_reward' not in outcome
                                             for outcome in outcomes.values()):
            raise RuntimeError('Incomplete experiment; temporary checkpoints retained')
        if self.before is None:
            raise RuntimeError('No verified staging baseline; temporary checkpoints retained')
        changed = {component: {path: stamp for path, stamp in self._files(component).items()
                               if self.before[component].get(path) != stamp}
                   for component in self.before}
        evaluator = Path(evaluator_checkpoint) if evaluator_checkpoint else None
        if evaluator is not None and not evaluator.is_symlink():
            evaluator = evaluator.resolve()
        runners = [path for path in changed['framework_state']
                   if path.name.startswith(f'QuantumExperimentRunner_{position}_')]
        models = {path.name: path for path in changed['model_state']}
        if len(runners) != 1:
            raise RuntimeError('Missing exact runner checkpoint; temporary files retained')
        if evaluator not in changed['framework_state'] or not evaluator.name.startswith('MultiRunEvaluator_'):
            evaluator = None
        checkpoint = runners[0]
        if not expected.issubset({name.split('(', 1)[0] for name in models}):
            self.verify_runner_results(checkpoint, position, outcomes, results.get('winner'))
        paths = [checkpoint, *models.values(), *([evaluator] if evaluator is not None else [])]
        key = self.key(position)
        if self.publisher is None:
            self._handoff(key, checkpoint, models, evaluator)
        else:
            self.publisher.submit(key, paths, partial(self._handoff_staged, key, checkpoint, models, evaluator))
        for path in paths:
            component = path.parent.parent.name
            for registry in (self.config.backup_registry, self.manager.backup_registry, self.manager.new_entries):
                entries = registry.get(component, {})
                if entries.get(path.name) == str(path):
                    entries.pop(path.name)

    def remove_verified_log(self, key, log):
        try:
            pinned = self.run.store.open_published(**self.run.identity)
            if pinned.read(key, 'log') == log.read_bytes():
                log.unlink()
                return True
            raise ValueError('Published log differs')
        except Exception as error:
            try:
                print(f'Log backup pending for {key}; temporary log retained: {error}', flush=True)
            except Exception:
                pass
            return False

    def _handoff_staged(self, key, checkpoint, models, evaluator, moved):
        return self._handoff(key, moved[checkpoint], {name: moved[path] for name, path in models.items()},
                             moved.get(evaluator))

    @staticmethod
    def verify_runner_results(checkpoint, position, outcomes, winner):
        with checkpoint.open('rb') as stream:
            saved = pickle.load(stream)
            if stream.read(1):
                raise ValueError('Unexpected trailing runner checkpoint bytes')
        stored = saved.get('results', {})
        frames = saved.get('frames_count')
        if (saved.get('is_complete') is not True or saved.get('id') != position
                or saved.get('winner') != winner or set(stored) != set(outcomes)
                or type(frames) is not int or frames <= 0):
            raise RuntimeError('Incomplete saved runner; temporary files retained')
        for model, result in outcomes.items():
            record = stored[model]
            history = record.get('model_results', {}).get('reward_list', ())
            if (record.get('error') or record.get('frames_count') != frames or len(history) != frames
                    or 'final_reward' not in record or any(record.get(key) != result.get(key)
                        for key in ('final_reward', 'frames_count', 'seed'))):
                raise RuntimeError(f'Incomplete saved runner history for {model}; temporary files retained')

    def _handoff(self, key, checkpoint, models, evaluator, *, log=None):
        paths = [checkpoint, *models.values()]
        stamps = {path: self._stamp(path) for path in paths}
        digests = {path: self._digest(path) for path in paths}

        def publish():
            self._publish_finished(key, checkpoint, models=models)
            pinned = self.run.store.open_published(**self.run.identity)
            record = pinned.experiments[key]
            for path, reference in [(checkpoint, record['state']),
                                    *((path, record['models'][name]) for name, path in models.items())]:
                if reference['sha256'] != digests[path] or reference['size'] != stamps[path][2]:
                    raise RuntimeError('Pinned Git checkpoint reference differs')
                self.run.store.read(pinned.head, reference['path'], reference['size'], reference['sha256'])
        self._retry(publish)
        self.verified_checkpoints.add(key)
        self._release_experiment(key)
        if any(path.is_symlink() or self._stamp(path) != stamps[path]
               or self._digest(path) != digests[path] for path in paths):
            raise RuntimeError('Temporary checkpoints changed during publication; no runner or model files deleted')
        for path in paths:
            path.unlink()

        if log is not None:
            try:
                def publish_log():
                    self._publish_finished(key, None, log=log)
                self._retry(publish_log)
            except Exception as error:
                _notice(f'Log backup pending for {key}: {error.__cause__ or error!r}')
        if evaluator is None:
            return True
        try:
            if evaluator.is_symlink():
                raise RuntimeError('Evaluator staging must not be a symbolic link')
            stamp = self._stamp(evaluator)
        except FileNotFoundError:
            return True
        except Exception as error:
            self.backup_pending = True
            _notice(f'{key}: Evaluator cleanup pending — {error}')
            return False

        def publish_evaluator():
            digest = self._digest(evaluator)
            reference = self._publish_drive(key, evaluator, digest)
            self._publish_finished(key, None, evaluator=reference)
            pinned = self.run.store.open_published(**self.run.identity)
            if pinned.experiments[key].get('evaluator') != reference:
                raise RuntimeError('Pinned evaluator reference differs')
        try:
            self._retry(publish_evaluator, 'Evaluator backup')
        except Exception as error:
            _notice(f'{key}: Evaluator backup failed — {error.__cause__ or error}; runner and models verified in Git')
        try:
            if evaluator.is_symlink() or self._stamp(evaluator) != stamp:
                raise RuntimeError('Temporary evaluator changed during publication')
            evaluator.unlink()
        except FileNotFoundError:
            pass
        except Exception as error:
            self.backup_pending = True
            _notice(f'{key}: Evaluator cleanup pending — {error}')
            return False
        return True
