import hashlib
import pickle
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'notebooks'))

from cohort_run_publication import RunCohort
from daqr.config.experiment_reservations import claim_experiment, legacy_runner_active
from daqr.evaluation import multi_run_evaluator
from p155_remote_archive import ExperimentArchive


IDENTITY = dict(pipeline='pipeline-170', execution='hybrid-ten-runs', cohort='S2Tb')


class Git:
    def __init__(self):
        self.refs = {}
        self.experiments = {}
        self.unavailable = False

    def _api(self, endpoint, *, method, payload=None):
        if self.unavailable:
            raise OSError('Git unavailable')
        if method == 'DELETE':
            self.refs.pop(endpoint.removeprefix('/git/refs/'))
            return
        ref = payload['ref'].removeprefix('refs/')
        if ref in self.refs:
            raise HTTPError(endpoint, 422, 'already reserved', None, None)
        self.refs[ref] = payload['sha']

    def ref(self, name):
        return self.refs.get(name)

    def open_published(self, **identity):
        assert identity == IDENTITY
        body = pickle.dumps(dict(id=1, is_complete=True, frames_count=4000,
            results={'Oracle': dict(frames_count=4000, final_reward=2)}, winner='Oracle'))
        return SimpleNamespace(experiments=self.experiments, read=lambda key, kind: body)


def archive_for(git):
    archive = object.__new__(ExperimentArchive)
    archive.config = SimpleNamespace(allocator='Dynamic', attack_type='none', models=['Oracle'])
    archive.run = SimpleNamespace(identity=IDENTITY, store=git, head='starting-pin', experiments={})
    archive.run.refresh = lambda: setattr(archive.run, 'experiments', dict(git.experiments))
    archive._experiment_reservations = {}
    return archive


def test_two_workers_skip_only_the_busy_position_then_restore_its_saved_result():
    git = Git()
    first, second = archive_for(git), archive_for(git)
    with first.experiment_scope(1, 4000) as primary:
        assert primary is True
        with second.experiment_scope(1, 4000) as duplicate:
            assert duplicate is None
        with second.experiment_scope(2, 6000) as next_run:
            assert next_run is True
        assert len(git.refs) == 2
        git.experiments['Dynamic/none/1'] = {'state': {'sha256': 'saved'}}
        first._release_experiment('Dynamic/none/1')
        second._release_experiment('Dynamic/none/2')
    with second.experiment_scope(1, 4000) as saved:
        assert saved['results']['Oracle']['final_reward'] == 2
    assert not git.refs


def test_evaluator_defers_busy_or_unverified_keys_without_losing_next_position(monkeypatch):
    git = Git()
    archive = archive_for(git)
    assert claim_experiment(git, IDENTITY, 'Dynamic/none/1', 'pin')
    executed = []
    evaluator = object.__new__(multi_run_evaluator.MultiRunEvaluator)
    evaluator._experiment_archive = archive
    evaluator.configs = SimpleNamespace(attack_type='none', category_map={}, runs=2,
                                       base_capacity=False, scale=1)
    evaluator.base_frames, evaluator.frame_step = 4000, 2000
    evaluator.env_experiments = {}
    evaluator.update_configs = lambda **kwargs: None
    evaluator._run_experiment = lambda number, *_: executed.append(number+1)
    monkeypatch.setattr(multi_run_evaluator, 'sync_completed_status', lambda _config: None)
    assert evaluator.run_experiments_parallel(max_workers=2) == {}
    assert executed == [2]
    git.unavailable = True
    assert evaluator.run_experiment(0) is None
    assert executed == [2]


def test_publication_uses_current_cohort_head_and_preserves_other_workers():
    git = Git()
    run = object.__new__(RunCohort)
    run.store, run.identity, run.head = git, IDENTITY, 'stale'
    existing = {'Dynamic/none/1': {'state': 'verified'}}
    git.open_run = lambda **identity: SimpleNamespace(head='current', branch='runs/native',
        prior={'commit':'current'}, experiments=dict(existing))
    def save(key, checkpoint, **kwargs):
        assert run.head == 'current'
        run.experiments[key] = {'state':checkpoint}
        run.head = 'written'
    run.save_finished = save
    run.publish = lambda: run.experiments == dict(existing, **{'Dynamic/none/2': {'state':'new'}}) or pytest.fail('Lost saved work')
    run.publish_finished('Dynamic/none/2', 'new')
    assert not git.refs
    git.open_run = lambda **identity: SimpleNamespace(head='unknown', branch='runs/native',
        prior={'commit':'current'}, experiments=dict(existing))
    with pytest.raises(RuntimeError, match='unpublished work'):
        run.publish_finished('Dynamic/none/3', 'another')
    assert not git.refs


def test_legacy_guard_accepts_only_the_matching_coordination_protocol():
    heartbeat = dict(state='running', execution=IDENTITY['execution'], updated=10, heartbeatTimeout=60)
    assert legacy_runner_active(heartbeat, IDENTITY['execution'], now=30)
    heartbeat['experimentReservations'] = True
    assert not legacy_runner_active(heartbeat, IDENTITY['execution'], now=30)
    assert legacy_runner_active(heartbeat, 'different-execution', now=30)
    assert not legacy_runner_active(dict(heartbeat, state='done'), IDENTITY['execution'], now=30)


def test_optional_drive_and_log_failures_follow_verified_git_checkpoint(tmp_path):
    key = 'Dynamic/none/1'
    archive = archive_for(Git())
    archive.verified_checkpoints = set()
    archive.backup_pending = False
    archive.sleep = lambda _seconds: None
    runner, model, evaluator, log = (tmp_path / name for name in ('runner', 'model', 'evaluator', 'log'))
    for path in (runner, model, evaluator, log):
        path.write_bytes(path.name.encode())
    def reference(path):
        data = path.read_bytes()
        return dict(path=path.name, size=len(data), sha256=hashlib.sha256(data).hexdigest())
    refs = dict(state=reference(runner), models={'Oracle': reference(model)})
    verified = []
    archive.run.store.open_published = lambda **_identity: SimpleNamespace(head='pin', experiments={key: refs})
    archive.run.store.read = lambda _head, path, _size, _sha: verified.append(path)
    def publish(_key, checkpoint, **items):
        if items.get('log') is not None:
            raise OSError('Log unavailable')
        assert checkpoint == runner
    def drive(_key, _path, _digest):
        assert verified == ['runner', 'model']
        assert not runner.exists() and not model.exists()
        raise OSError('Drive unavailable')
    archive._publish_finished = publish
    archive._publish_drive = drive
    assert archive._handoff(key, runner, {'Oracle': model}, evaluator, log=log)
    assert archive.verified_checkpoints == {key}
    assert log.is_file()
