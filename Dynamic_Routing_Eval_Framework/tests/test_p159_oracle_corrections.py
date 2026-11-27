import copy
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'notebooks'))

from p159_oracle_corrections import correct_result


class OracleCorrectionTest(unittest.TestCase):
    def setUp(self):
        self.checkpoint = dict(
            id=8, allocator_id='Random', frames_count=2, is_complete=True,
            results={'Oracle': dict(attack_type='adaptive', frames_count=2,
                                   model_results=dict(path_action_list=[(0, 0), (1, 0)],
                                                      reward_list=[0.5, 1.25]))},
            environment=SimpleNamespace(get_environment_info=lambda: {
                'reward_functions': [[0.5], [0.75]], 'attack_pattern': np.ones((2, 2))}))
        self.result = dict(attack_type='adaptive', frames_count=2, final_reward=0.5, avg_reward=0.25,
                           model_results=dict(oracle_path=1, oracle_action=0, regret_list=[0.5, 1.0],
                                              final_regret=1.0, reward_list=[0.25, 0.5],
                                              path_action_list=[(1, 0), (1, 0)]))

    def test_only_the_original_experiments_oracle_updates_regret(self):
        original = copy.deepcopy(self.result)
        updated, proof = correct_result(self.result, self.checkpoint, 'Random/adaptive/8')
        self.assertEqual(self.result, original)
        self.assertEqual(proof['originalDecision'], [0, 0])
        self.assertEqual(updated['model_results']['regret_list'], [0.25, 0.5])
        self.assertEqual(updated['model_results']['final_regret'], 0.5)
        self.assertEqual(updated['final_reward'], original['final_reward'])
        for field in ('reward_list', 'path_action_list'):
            self.assertEqual(updated['model_results'][field], original['model_results'][field])

    def test_wrong_experiment_or_unreproducible_history_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'does not belong'):
            correct_result(self.result, self.checkpoint, 'Random/adaptive/9')
        self.result['model_results']['regret_list'][-1] = 0.93
        with self.assertRaisesRegex(ValueError, 'was not reproduced'):
            correct_result(self.result, self.checkpoint, 'Random/adaptive/8')
