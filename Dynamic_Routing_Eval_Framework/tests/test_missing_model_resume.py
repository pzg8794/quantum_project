from contextlib import redirect_stdout
import gzip
import hashlib
from io import StringIO
import pickle
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'notebooks'))

from cohort_run_publication import RunCohort, SharedCohortStore
from daqr.evaluation.experiment_runner import QuantumExperimentRunner
from p159_reverse_launcher import (
    EXECUTION, complete_models, display_new_model_results, exact_random_allocation, restore_legacy_config,
)


class MissingModelResumeTest(unittest.TestCase):
    def test_random_allocation_requires_an_exact_unique_saved_trace_match(self):
        import numpy as np

        allocation = (8, 9, 8, 10)
        mask = np.ones((4, 4), dtype=int)
        history = np.cumsum(allocation)
        saved = {'Oracle': {'final_reward': history[-1], 'model_results': {
            'path_action_list': [(route, 0) for route in range(4)], 'reward_list': history}}}
        tables = {capacity: [np.array([capacity])] * 4 for capacity in range(1, 33)}
        self.assertEqual(exact_random_allocation(saved, mask, tables), allocation)
        constant = {capacity: [np.array([1])] * 4 for capacity in range(1, 33)}
        saved['Oracle']['model_results']['reward_list'] = [1, 2, 3, 4]
        saved['Oracle']['final_reward'] = 4
        with self.assertRaisesRegex(ValueError, 'not uniquely supported'):
            exact_random_allocation(saved, mask, constant)

    def test_legacy_runner_uses_its_own_environment_and_checked_peer_config(self):
        legacy_env = SimpleNamespace(allocator='Default', attack='No', frame_length=16000,
                                     get_environment_info=lambda: {'reward_functions': [[0.25, 0.75]]})
        algorithm_configs = {'Oracle': {'seed_offset': 200}}
        peer_config = SimpleNamespace(allocator='Default', attack_type='none', scale=1.5,
                                      base_capacity=False, env_type='stochastic',
                                      algorithm_configs=algorithm_configs,
                                      base_model=SimpleNamespace(optimal_actions=[(0, 54, 0.5)]))
        peer = dict(configs=peer_config, environment=SimpleNamespace(attack_rate=0),
                    capacity=22000, frames_count=22000, id=10,
                    is_complete=True, allocator_id='Default', results={'Oracle': {}})
        snapshot = SimpleNamespace(identity={'cohort': 'S1.5T'},
                                   experiments={'Default/none/10': {'state': {'sha256': 'peer-sha'}}},
                                   read=lambda *_args: pickle.dumps(peer))
        runner = dict(environment=legacy_env, capacity=16000, cap_id=24000, frames_count=16000,
                      physics_params={}, experiment_seed=11234, algorithm_configs=algorithm_configs,
                      key_attrs=dict(actk_type='none', env_type='stochastic', frame_length='16000'),
                      results={'Oracle': dict(attack_type='none', frames_count=16000, seed=11434,
                                              model_results=dict(path_action_list=[(0, 1)] * 16000,
                                                                 reward_list=[0.75] * 16000))})
        templates = {}
        plan = dict(models=['Oracle'], runs=10)
        config, digest = restore_legacy_config(snapshot, 'Default/none/7', runner, templates, plan)
        self.assertIs(config.environment, legacy_env)
        self.assertEqual((config.runs, digest), (7, 'peer-sha'))
        self.assertEqual(config.base_model.optimal_actions, [(0, 1, 0.75)])
        self.assertEqual(templates['Default/none/10'][0].base_model.optimal_actions, [(0, 54, 0.5)])
        self.assertFalse(hasattr(templates['Default/none/10'][0], 'environment'))
        runner['results']['Oracle']['model_results']['path_action_list'][0] = (0, 54)
        with self.assertRaisesRegex(ValueError, 'Saved Oracle decision'):
            restore_legacy_config(snapshot, 'Default/none/7', runner, templates, plan)
        with self.assertRaisesRegex(ValueError, 'Original environment'):
            restore_legacy_config(snapshot, 'Default/none/7', {**runner, 'cap_id': 1}, templates, plan)

    def test_zero_retry_flag_controls_the_three_attempt_limit(self):
        rewards = iter(())
        attempted = []

        class Model:
            resumed = False

            def __init__(self, **_kwargs):
                self.reward = next(rewards)
                attempted.append(self.reward)

            def run(self, **_kwargs):
                return None

            def get_results(self):
                return {'final_reward': self.reward}

        runner = QuantumExperimentRunner.__new__(QuantumExperimentRunner)
        runner.configs = SimpleNamespace(attack_type='adaptive')
        runner.results = {}
        runner.experiment_seed = 100
        runner.capacity = runner.frames_count = 1
        runner.environment = SimpleNamespace(get_environment_info=lambda: {
            'contexts': [], 'reward_functions': [], 'attack_pattern': []})
        runner.algorithm_configs = {'New': dict(model_class=Model, seed_offset=1,
                                                runner_type='batch', kwargs={})}
        for enabled, samples, expected_attempts, expected_reward in (
                (True, [0.0, 0.0043989323, 0.004, 0.003, 0.02], 5, 0.02),
                (False, [0.0, 0.0, 0.0, 0.02], 3, 0.0)):
            with self.subTest(retry_zero_reward=enabled), redirect_stdout(StringIO()):
                rewards = iter(samples)
                attempted.clear()
                runner.configs.retry_zero_reward = enabled
                result, _model = runner.run_algorithm('New')
                self.assertEqual(len(attempted), expected_attempts)
                self.assertEqual(result['final_reward'], expected_reward)
                self.assertEqual(result.get('zero_reward_retries', 0), 4 if enabled else 0)
                self.assertEqual(result['retries'], 0)

    def test_display_uses_native_format_and_winner_without_changing_results(self):
        saved = {'Oracle': {'final_reward': 100}, 'Existing': {'final_reward': 60, 'efficiency': 60}}
        additions = {'New': {'final_reward': 75}}
        checkpoint = dict(id=3, results=saved, environment='Saved environment', frames_count=8000,
                          capacity=4000, configs=SimpleNamespace(allocator='Default', scale=1.5,
                              attack_strategy='Markov', attack_rate=0.25, thresholds={}))

        output = StringIO()
        with redirect_stdout(output):
            display_new_model_results(checkpoint, {}, additions)
        self.assertIn('EXPERIMENT RESULTS SUMMARY', output.getvalue())
        self.assertIn('Reward=0075.00, Efficiency=075.0%', output.getvalue())
        self.assertIn('Winner:New', output.getvalue())
        self.assertIn('Gap:025.0%', output.getvalue())
        self.assertIn('SCapacity=6000', output.getvalue())
        self.assertEqual(additions, {'New': {'final_reward': 75}})
        self.assertNotIn('New', saved)

    def test_published_staged_and_native_models_skip_without_per_model_output(self):
        model = 'iCEpochGreedyNeuralUCB'
        identity = dict(pipeline='pipeline-159', execution='test', cohort='S1T')
        published, staged, original = ('Default/none/3', 'Default/none/2', 'Default/none/1')
        result = dict(algorithm=model, final_reward=3, frames_count=2,
                      model_results={field: [0, 1] for field in
                                     ('path_action_list', 'reward_list', 'regret_list')})

        def packed(key):
            return gzip.compress(pickle.dumps(dict(identity, key=key, checkpoint_sha256='state',
                                                   model=model, result=result)))

        snapshot = SimpleNamespace(identity=identity, head='test-pin', experiments={
            published: {'state': {'sha256': 'state'}, 'modelResults': {model: {}}},
            staged: {'state': {'sha256': 'state'}},
            original: {'state': {'sha256': 'state'}},
        }, read_model_addition=lambda *args: packed(published))
        original_checkpoint = dict(id=1, is_complete=True, allocator_id='Default',
                                   results={'Oracle': {'final_reward': 10}, model: result})
        plan = dict(cohorts=['S1T'], allocators=['Default'], threats=['none'], runs=3, models=['Oracle'])
        workflow = dict(executionBinding={'executionId': EXECUTION}, plan=plan)
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            (output_dir / 'S1T-Default-none-2-state.pkl.gz').write_bytes(packed(staged))
            options = SimpleNamespace(models=[model], output=output_dir, cohort=None,
                                      experiment=None, publish=False)
            output = StringIO()
            with (patch('daqr.config.tae_workflow.WorkflowStore.load', return_value=(None, {}, workflow)),
                  patch('cohort_run_publication.SharedCohortStore',
                        return_value=SimpleNamespace(open_published=lambda *args: snapshot)),
                  patch.object(snapshot, 'read', create=True,
                               return_value=pickle.dumps(original_checkpoint)) as read,
                  patch.object(QuantumExperimentRunner, 'complete_saved_models') as compute,
                  patch('p159_reverse_launcher.display_new_model_results') as display,
                  redirect_stdout(output)):
                self.assertTrue(complete_models(options))
            read.assert_called_once_with(original, 'state')
            compute.assert_not_called()
            display.assert_not_called()
            self.assertNotIn('Default/none/', output.getvalue())

    def test_only_missing_model_runs_and_original_results_stay_unchanged(self):
        saved = {
            'is_complete': True, 'frames_count': 2, 'experiment_seed': 300,
            'configs': SimpleNamespace(), 'environment': SimpleNamespace(mask=[]),
            'algorithm_configs': {}, 'results': {'Oracle': {'final_reward': 10},
                                                 'Completed': {'final_reward': 0}},
        }
        manager = SimpleNamespace(mode='local', remote_available=False, dir=Path('/tmp'),
                                  backup_registry={})
        result = dict(algorithm='New', final_reward=3, frames_count=2,
                      model_results={field: [0, 1] for field in
                                     ('path_action_list', 'reward_list', 'regret_list')})

        def run(runner, name, *, base_model):
            self.assertEqual((name, base_model), ('New', 'Oracle'))
            self.assertTrue(runner.configs.use_last_backup)
            self.assertEqual(runner.configs.resume_scope, 'all')
            self.assertFalse(runner.configs.overwrite)
            runner.environment.mask.append(1)
            runner.results['Oracle']['final_reward'] = 1
            return result, SimpleNamespace(resumed=True)

        with patch.object(QuantumExperimentRunner, 'run_algorithm', run):
            additions = QuantumExperimentRunner.complete_saved_models(
                saved, {'Completed': {}, 'New': {'seed_offset': 23}}, manager)
        self.assertEqual(additions, {'New': result})
        self.assertEqual(saved['results']['Oracle']['final_reward'], 10)
        self.assertEqual(saved['environment'].mask, [])
        with patch.object(QuantumExperimentRunner, 'run_algorithm', side_effect=AssertionError):
            self.assertEqual(QuantumExperimentRunner.complete_saved_models(
                saved, {'Completed': {}}, manager), {})

    def test_publication_verifies_addition_before_advancing_and_preserves_state(self):
        key = 'Default/none/1'
        record = {'state': {'sha256': 'original'}, 'models': {'existing': {'path': 'original.pkl'}}}
        staged = {}
        advanced = []

        def commit(parent, tree, files, message):
            staged.update(files)
            return 'new-head', None

        def read(head, path, size, digest):
            self.assertFalse(advanced)
            self.assertEqual((head, size, digest), (
                'new-head', len(staged[path]), hashlib.sha256(staged[path]).hexdigest()))

        store = SimpleNamespace(_read_index=lambda *args: {'experiments': {key: record}},
                                _commit=commit, tree=lambda head: 'tree', read=read,
                                encode=SharedCohortStore.encode, advance=lambda *args: advanced.append(args))
        run = RunCohort(store, {}, 'branch', 'original-head', None)
        with self.assertRaisesRegex(ValueError, 'Original runner changed'):
            run.save_model_additions([(key, 'New', 'stale', b'new-model')])
        with patch.object(store, 'read', side_effect=ValueError('readback differs')):
            with self.assertRaisesRegex(ValueError, 'readback differs'):
                run.save_model_additions([(key, 'New', 'original', b'new-model')])
        self.assertFalse(advanced)
        self.assertTrue(run.save_model_additions([(key, 'New', 'original', b'new-model')]))
        self.assertEqual(advanced, [('heads/branch', 'new-head')])
        self.assertFalse(run.save_model_additions([(key, 'New', 'original', b'new-model')]))
        self.assertEqual(run.experiments[key]['state'], record['state'])
        self.assertEqual(run.experiments[key]['models'], record['models'])
        with self.assertRaisesRegex(ValueError, 'Refusing to replace'):
            run.save_model_additions([(key, 'New', 'original', b'different')])

    def test_reconstructed_runner_and_model_advance_together_after_readback(self):
        key = 'Default/none/1'
        original = {'recoveredState': {'kind': 'completed-results-only', 'sha256': 'source'},
                    'log': {'path': 'original.log'}}
        store = SimpleNamespace(_read_index=lambda *args: {'experiments': {key: original}},
                                _commit=lambda *args: ('new-head', None), tree=lambda head: 'tree',
                                encode=SharedCohortStore.encode)
        run = RunCohort(store, {}, 'branch', 'old-head', None)
        runner = b'reconstructed'
        reference = run.reconstructed_state(key, original['recoveredState'], runner)
        additions = [(key, 'New', reference['sha256'], b'new-model')]
        with patch.object(store, 'advance', create=True) as advance:
            with patch.object(store, 'read', side_effect=ValueError('readback differs'), create=True):
                with self.assertRaisesRegex(ValueError, 'readback differs'):
                    run.save_model_additions(additions, reconstructed={key: runner})
            advance.assert_not_called()
            with patch.object(store, 'read', create=True) as read:
                self.assertTrue(run.save_model_additions(additions, reconstructed={key: runner}))
                self.assertEqual(read.call_count, 2)
                self.assertFalse(run.save_model_additions(additions, reconstructed={key: runner}))
            advance.assert_called_once_with('heads/branch', 'new-head')
        self.assertEqual(run.experiments[key]['recoveredState'], original['recoveredState'])
        self.assertEqual(run.experiments[key]['log'], original['log'])
        self.assertEqual(run.experiments[key]['state'], reference)
