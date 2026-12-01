import copy
from pathlib import Path
import pickle
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'notebooks'))
from paper_saved_model_inputs import verify_original_model
from paper8_missing_model import complete, publish_native_staging
from daqr.config.pipeline_backup_index import GitHubRateLimited
from route_mediation_replay import MODEL


class OriginalModelInputTest(unittest.TestCase):
    def setUp(self):
        self.payload = dict(id='Oracle', frame_number=2, capacity=4, allocator_id='Default',
            key_attrs={'actk_type': 'none'}, is_complete=False, current_frame=2,
            path_action_list=[[0, 0], [0, 0]], reward_list_total=[1.0, 2.0],
            regret_list=[0, 0], total_reward=2.0,
            X_n=[[np.array([1.0])], [np.array([1.0])]], reward_list=[[1.0], [0.5]],
            attack_list=np.ones((2, 2), dtype=np.int8))
        self.saved = {
            'Oracle': dict(frames_count=2, attack_type='none', final_reward=2.0,
                model_results=dict(path_action_list=[[0, 0], [0, 0]], reward_list=[1.0, 2.0], regret_list=[0, 0])),
            'GNeuralUCB': dict(frames_count=2, attack_type='none', final_reward=1.0,
                model_results=dict(path_action_list=[[1, 0], [1, 0]], reward_list=[0.5, 1.0], regret_list=[0.5, 1.0]))}

    def verify(self, payload):
        return verify_original_model(payload, self.saved, model='Oracle', frames=2,
            allocator='Default', threat='none', scaled_capacity=4)

    def test_complete_histories_not_a_stale_model_flag_establish_the_original_input(self):
        contexts, rewards, mask = self.verify(self.payload)
        self.assertIs(contexts, self.payload['X_n'])
        self.assertIs(rewards, self.payload['reward_list'])
        self.assertTrue(np.array_equal(mask, self.payload['attack_list']))
        self.assertFalse(self.payload['is_complete'])

    def test_wrong_native_identity_is_rejected(self):
        for field, value in [('frame_number', 3), ('capacity', 2), ('allocator_id', 'Random'), ('id', 'Other')]:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'another saved experiment'):
                self.verify(dict(self.payload, **{field: value}))

    def test_own_model_trace_must_match_the_saved_original(self):
        with self.assertRaisesRegex(ValueError, 'histories differ'):
            self.verify(dict(self.payload, reward_list_total=[1.0, 1.9]))

    def test_raw_rewards_must_also_reproduce_every_other_saved_model(self):
        changed = copy.deepcopy(self.payload)
        changed['reward_list'][1][0] = 0.6
        with self.assertRaisesRegex(ValueError, 'Original reward trace not reproduced for GNeuralUCB'):
            self.verify(changed)

    def test_wrong_original_attack_matrix_is_rejected(self):
        changed = copy.deepcopy(self.payload)
        changed['attack_list'][1, 0] = 0
        with self.assertRaisesRegex(ValueError, 'Original reward trace not reproduced'):
            self.verify(changed)


class PaperBackfillPersistenceTest(unittest.TestCase):
    def fixture(self, staging, record):
        identity = dict(pipeline='pipeline-165', execution='p165-paper-original', cohort='S1T')
        snapshot = SimpleNamespace(identity=identity, experiments={'Default/none/1': record},
            read=Mock(side_effect=AssertionError('Saved input must not run again')),
            read_model_addition=Mock(side_effect=AssertionError('Verified saved addition must be skipped')))
        workflow = dict(executionBinding=dict(executionId=identity['execution'], storage={}),
            plan=dict(cohorts=['S1T'], allocators=['Default'], threats=['none'], runs=1),
            settings=dict(base_frames=2, frame_step=1))
        args = SimpleNamespace(pipeline=165, staging=staging, cohort=None, allocator=None, limit=None,
            defer_publication=False)
        return args, snapshot, workflow

    def test_saved_model_is_skipped_from_its_exact_pinned_binding(self):
        digest = 'a' * 64
        record = dict(state={'sha256': digest}, modelResults={MODEL: dict(stateSha256=digest, sha256='b'*64, size=100)})
        with tempfile.TemporaryDirectory() as directory:
            args, snapshot, workflow = self.fixture(Path(directory), record)
            with (patch('paper8_missing_model.WorkflowStore') as workflows,
                  patch('paper8_missing_model.SharedCohortStore') as stores,
                  patch('paper8_missing_model.complete_verified_model') as run):
                workflows.return_value.load.return_value = ('head', {'Pipeline_165': {'table': {'status': 'done'}}}, workflow)
                stores.return_value.open_published.return_value = snapshot
                self.assertEqual(complete(args), (0, 1, 0))
                run.assert_not_called()
                snapshot.read.assert_not_called()
                snapshot.read_model_addition.assert_not_called()

    def test_deferred_publication_keeps_completed_native_staging(self):
        digest = 'a' * 64
        with tempfile.TemporaryDirectory() as directory:
            staging = Path(directory)
            args, snapshot, workflow = self.fixture(staging, dict(state={'sha256': digest}))
            args.defer_publication = True
            checkpoint = dict(id=1, allocator_id='Default', frames_count=2, results={'Oracle': {'attack_type': 'none'}})
            snapshot.read = Mock(return_value=pickle.dumps(checkpoint))
            with (patch('paper8_missing_model.WorkflowStore') as workflows,
                  patch('paper8_missing_model.SharedCohortStore') as stores,
                  patch('paper8_missing_model.complete_verified_model', return_value={'new': True}) as run,
                  patch('paper8_missing_model.model_result'), patch('paper8_missing_model.display_new_model_results'),
                  patch('paper8_missing_model.publish_saved_batch') as publish):
                workflows.return_value.load.return_value = ('head', {'Pipeline_165': {'table': {'status': 'done'}}}, workflow)
                stores.return_value.open_published.return_value = snapshot
                self.assertEqual(complete(args), (1, 0, 0))
                run.assert_called_once()
                publish.assert_not_called()
                self.assertTrue((staging / f'S1T-Default-none-1-{digest}.pkl.gz').is_file())

    def test_publication_retry_reuses_staged_result_without_running_model_again(self):
        digest = 'a' * 64
        with tempfile.TemporaryDirectory() as directory:
            args, snapshot, workflow = self.fixture(Path(directory), dict(state={'sha256': digest}))
            args.defer_publication, args.publication_retry_at = True, 123
            checkpoint = dict(id=1, allocator_id='Default', frames_count=2, results={'Oracle': {'attack_type': 'none'}})
            snapshot.read = Mock(return_value=pickle.dumps(checkpoint))
            with (patch('paper8_missing_model.WorkflowStore') as workflows,
                  patch('paper8_missing_model.SharedCohortStore') as stores,
                  patch('paper8_missing_model.complete_verified_model', return_value={'new': True}) as run,
                  patch('paper8_missing_model.model_result'), patch('paper8_missing_model.display_new_model_results'),
                  patch('paper8_missing_model.time', return_value=0), patch('paper8_missing_model.sleep') as sleep,
                  patch('paper8_missing_model.publish_saved_batch', return_value=snapshot) as publish):
                workflows.return_value.load.return_value = ('head', {'Pipeline_165': {'table': {'status': 'done'}}}, workflow)
                stores.return_value.open_published.return_value = snapshot
                self.assertEqual(complete(args), (1, 0, 0))
                run.assert_called_once()
                publish.assert_called_once()
                sleep.assert_called_once_with(123)
                self.assertFalse(args.defer_publication)
                self.assertFalse(list(Path(directory).glob('*.pkl.gz')))

    def test_publication_quota_does_not_hold_up_the_next_cohort(self):
        digest, events = 'a' * 64, []
        with tempfile.TemporaryDirectory() as directory:
            args, first, workflow = self.fixture(Path(directory), dict(state={'sha256': digest}))
            args.model_inputs = Path(directory) / 'source-inputs.json'
            workflow['plan']['cohorts'] = ['S1T', 'S2T']
            snapshots = {'S1T': first, 'S2T': SimpleNamespace(
                identity={**first.identity, 'cohort': 'S2T'},
                experiments={'Default/none/1': dict(state={'sha256': digest})})}
            for cohort, snapshot in snapshots.items():
                snapshot.read = Mock(return_value=pickle.dumps(dict(cohort=cohort, id=1,
                    allocator_id='Default', frames_count=2, results={'Oracle': {'attack_type': 'none'}})))
            def run(checkpoint, *_):
                events.append('compute:' + checkpoint['cohort'])
                return {'new': True}
            def publish(store, snapshot, *_args, **_kwargs):
                self.assertFalse(store.wait_for_quota)
                events.append('publish:' + snapshot.identity['cohort'])
                if events.count('publish:S1T') == 1:
                    raise GitHubRateLimited(123, primary=True)
                return snapshot
            with (patch('paper8_missing_model.WorkflowStore') as workflows,
                  patch('paper8_missing_model.SharedCohortStore') as stores,
                  patch('paper_saved_model_inputs.SavedModelInputRecovery'),
                  patch('paper8_missing_model.complete_verified_model', side_effect=run) as learner,
                  patch('paper8_missing_model.model_result'), patch('paper8_missing_model.display_new_model_results'),
                  patch('paper8_missing_model.time', return_value=0),
                  patch('paper8_missing_model.sleep', side_effect=lambda delay: events.append('wait:' + str(delay))),
                  patch('paper8_missing_model.publish_saved_batch', side_effect=publish)):
                workflows.return_value.load.return_value = ('head', {'Pipeline_165': {'table': {'status': 'done'}}}, workflow)
                stores.return_value.wait_for_quota = True
                stores.return_value.open_published.side_effect = lambda *_args: snapshots[_args[-1]]
                self.assertEqual(complete(args), (2, 0, 0))
                self.assertEqual(learner.call_count, 2)
                self.assertLess(events.index('compute:S2T'), events.index('wait:123'))
                self.assertTrue(stores.return_value.wait_for_quota)
                self.assertFalse(list(Path(directory).glob('*.pkl.gz')))

    def test_background_publication_retries_while_the_next_cohort_computes(self):
        from daqr.config.publication_retry import PublicationRetryScheduler

        digest, events = 'a' * 64, []
        first_attempt, computed_second = Event(), Event()
        with tempfile.TemporaryDirectory() as directory:
            args, first, workflow = self.fixture(Path(directory), dict(state={'sha256': digest}))
            args.background_publication = True
            workflow['plan']['cohorts'] = ['S1T', 'S2T']
            snapshots = {'S1T': first, 'S2T': SimpleNamespace(identity={**first.identity, 'cohort': 'S2T'},
                experiments={'Default/none/1': dict(state={'sha256': digest})})}
            for cohort, snapshot in snapshots.items():
                snapshot.read = Mock(return_value=pickle.dumps(dict(cohort=cohort, id=1,
                    allocator_id='Default', frames_count=2, results={'Oracle': {'attack_type': 'none'}})))

            def run(checkpoint, *_):
                cohort = checkpoint['cohort']
                if cohort == 'S2T':
                    self.assertTrue(first_attempt.wait(2))
                    computed_second.set()
                events.append('compute:' + cohort)
                return {'new': True}

            def publish(store, snapshot, *_args, **_kwargs):
                cohort = snapshot.identity['cohort']
                events.append('publish:' + cohort)
                if cohort == 'S1T' and events.count('publish:S1T') == 1:
                    first_attempt.set()
                    raise GitHubRateLimited(.05)
                if cohort == 'S1T':
                    self.assertTrue(computed_second.is_set())
                return snapshot

            def open_snapshot(*identity, **named):
                return snapshots[named.get('cohort', identity[-1] if identity else None)]

            with (patch('paper8_missing_model.WorkflowStore') as workflows,
                  patch('paper8_missing_model.SharedCohortStore') as stores,
                  patch('paper8_missing_model.complete_verified_model', side_effect=run) as learner,
                  patch('paper8_missing_model.model_result'), patch('paper8_missing_model.display_new_model_results'),
                  patch('paper8_missing_model.publish_saved_batch', side_effect=publish),
                  patch('daqr.config.publication_retry.PublicationRetryScheduler',
                        side_effect=lambda: PublicationRetryScheduler(min_delay=.05, max_delay=.1))):
                workflows.return_value.load.return_value = ('head', {'Pipeline_165': {'table': {'status': 'done'}}}, workflow)
                stores.return_value.open_published.side_effect = open_snapshot
                self.assertEqual(complete(args), (2, 0, 0))
                self.assertEqual(learner.call_count, 2)
                self.assertEqual(events.count('publish:S1T'), 2)
                self.assertLess(events.index('compute:S2T'), events.index('publish:S1T', events.index('publish:S1T') + 1))
                self.assertFalse(list(Path(directory).glob('*.pkl.gz')))

    def test_background_identity_failure_retains_staging_without_repeating_science(self):
        digest = 'a' * 64
        with tempfile.TemporaryDirectory() as directory:
            args, snapshot, workflow = self.fixture(Path(directory), dict(state={'sha256': digest}))
            args.background_publication = True
            snapshot.read = Mock(return_value=pickle.dumps(dict(id=1, allocator_id='Default',
                frames_count=2, results={'Oracle': {'attack_type': 'none'}})))
            with (patch('paper8_missing_model.WorkflowStore') as workflows,
                  patch('paper8_missing_model.SharedCohortStore') as stores,
                  patch('paper8_missing_model.complete_verified_model', return_value={'new': True}) as learner,
                  patch('paper8_missing_model.model_result'), patch('paper8_missing_model.display_new_model_results'),
                  patch('paper8_missing_model.publish_saved_batch', side_effect=ValueError('Wrong experiment')) as publish):
                workflows.return_value.load.return_value = ('head', {'Pipeline_165': {'table': {'status': 'done'}}}, workflow)
                stores.return_value.open_published.return_value = snapshot
                self.assertEqual(complete(args), (1, 0, 1))
                learner.assert_called_once()
                publish.assert_called_once()
                self.assertTrue((Path(directory) / f'S1T-Default-none-1-{digest}.pkl.gz').is_file())

    def test_background_retry_coalesces_native_batches_and_later_jobs_reuse_the_publication(self):
        from hashlib import sha256

        digest = 'a' * 64
        keys = ['Default/none/1', 'Default/none/2']
        identity = dict(pipeline='pipeline-165', execution='p165-paper-original', cohort='S1T')
        records = {key: dict(state={'sha256': digest}) for key in keys}
        bodies = {key: key.encode() for key in keys}
        snapshot = SimpleNamespace(identity=identity, experiments=records,
            read_model_addition=Mock(side_effect=lambda key, _: bodies[key]))
        with tempfile.TemporaryDirectory() as directory:
            staging = Path(directory)
            paths = {key: staging / f'S1T-{key.replace("/", "-")}-{digest}.pkl.gz' for key in keys}
            for key, path in paths.items():
                path.write_bytes(bodies[key])
            entries = {key: (key, MODEL, digest, paths[key], sha256(bodies[key]).hexdigest(), None) for key in keys}
            with (patch('paper8_missing_model.SharedCohortStore') as stores,
                  patch('paper8_missing_model.model_result'),
                  patch('paper8_missing_model.publish_saved_batch', return_value=snapshot) as publish):
                stores.return_value.open_published.return_value = snapshot
                publish_native_staging(identity, [entries[keys[1]]], None)
                self.assertEqual({item[0] for item in publish.call_args.args[2]}, set(keys))
                self.assertTrue(paths[keys[0]].is_file())
                self.assertFalse(paths[keys[1]].exists())
                publish_native_staging(identity, [entries[keys[0]]], None)
                self.assertEqual(publish.call_count, 2)
                self.assertFalse(list(staging.iterdir()))
                publish_native_staging(identity, [entries[keys[0]]], None)
                self.assertEqual(publish.call_count, 2)
                snapshot.read_model_addition.assert_called_once_with(keys[0], MODEL)

    def test_producer_stage_survives_coalescing_until_its_own_job_acknowledges_it(self):
        from hashlib import sha256
        from daqr.config.publication_retry import PublicationRetryScheduler

        first_waiting, producer_staged, coalesced = Event(), Event(), Event()
        order, observed, jobs, published = [], {}, [], {}
        digest = 'a' * 64
        with tempfile.TemporaryDirectory() as directory:
            staging = Path(directory)
            args, snapshot, workflow = self.fixture(staging, dict(state={'sha256': digest}))
            args.background_publication = True
            workflow['plan']['runs'] = 6
            keys = [f'Default/none/{position}' for position in range(1, 7)]
            snapshot.experiments = {key: dict(state={'sha256': digest}) for key in keys}
            paths = {key: staging / f'S1T-{key.replace("/", "-")}-{digest}.pkl.gz' for key in keys}
            snapshot.read = Mock(side_effect=lambda key, _: pickle.dumps(dict(
                id=int(key.split('/')[-1]), allocator_id='Default',
                frames_count=int(key.split('/')[-1]) + 1, results={'Oracle': {'attack_type': 'none'}})))
            snapshot.read_model_addition = Mock(side_effect=lambda key, _: published[key])

            def publish(store, current, additions, **options):
                for key, name, state_sha, body in additions:
                    published[key] = body
                return current

            def coalesce(identity, entries, recovery):
                jobs.append(entries)
                if len(jobs) == 1:
                    order.append('first-job-waiting')
                    first_waiting.set()
                    try:
                        if not producer_staged.wait(2):
                            raise AssertionError('Producer did not expose its unqueued stage')
                        publish_native_staging(identity, entries, recovery)
                        order.append('coalesced')
                    finally:
                        coalesced.set()
                else:
                    publish_native_staging(identity, entries, recovery)
                    order.append('producer-job-acknowledged')

            def display(checkpoint, *_args):
                if checkpoint['id'] != 6:
                    return
                observed['first_job_waiting'] = first_waiting.wait(2)
                order.append('producer-staged')
                producer_staged.set()
                observed['coalesced'] = coalesced.wait(2)
                observed['producer_stage_retained'] = paths[keys[-1]].is_file()
                observed['admitted_stages_removed'] = all(not paths[key].exists() for key in keys[:-1])
                observed['coalesced_keys'] = set(published)
                if paths[keys[-1]].is_file():
                    observed['producer_body_sha'] = sha256(paths[keys[-1]].read_bytes()).hexdigest()
                order.append('producer-resumed')

            scheduler = PublicationRetryScheduler(logger=Mock())
            try:
                with (patch('paper8_missing_model.WorkflowStore') as workflows,
                      patch('paper8_missing_model.SharedCohortStore') as stores,
                      patch('paper8_missing_model.complete_verified_model', return_value={'new': True}) as learner,
                      patch('paper8_missing_model.model_result'),
                      patch('paper8_missing_model.display_new_model_results', side_effect=display),
                      patch('paper8_missing_model.publish_saved_batch', side_effect=publish) as publish_batch,
                      patch('paper8_missing_model.publish_native_staging', side_effect=coalesce),
                      patch('daqr.config.publication_retry.PublicationRetryScheduler', return_value=scheduler)):
                    workflows.return_value.load.return_value = (
                        'head', {'Pipeline_165': {'table': {'status': 'done'}}}, workflow)
                    stores.return_value.open_published.return_value = snapshot
                    self.assertEqual(complete(args), (6, 0, 0))
                    self.assertTrue(observed['first_job_waiting'])
                    self.assertTrue(observed['coalesced'])
                    self.assertTrue(observed['producer_stage_retained'])
                    self.assertTrue(observed['admitted_stages_removed'])
                    self.assertEqual(observed['coalesced_keys'], set(keys))
                    self.assertEqual(order, ['first-job-waiting', 'producer-staged', 'coalesced',
                                             'producer-resumed', 'producer-job-acknowledged'])
                    self.assertEqual([[entry[0] for entry in entries] for entries in jobs], [keys[:-1], keys[-1:]])
                    self.assertEqual(jobs[1][0][4], observed['producer_body_sha'])
                    self.assertEqual(learner.call_count, 6)
                    self.assertEqual([call.args[0]['id'] for call in learner.call_args_list], list(range(1, 7)))
                    self.assertFalse(list(staging.glob('*.pkl.gz')))
                    self.assertEqual(publish_batch.call_count, 2)
                    snapshot.read_model_addition.assert_not_called()
                    publish_native_staging(snapshot.identity, jobs[1], None)
                    snapshot.read_model_addition.assert_called_once_with(keys[-1], MODEL)
                    self.assertEqual(publish_batch.call_count, 2)
                    self.assertEqual(learner.call_count, 6)
            finally:
                producer_staged.set()
                self.assertTrue(scheduler.close(drain=False, timeout=2))


if __name__ == '__main__':
    unittest.main()
