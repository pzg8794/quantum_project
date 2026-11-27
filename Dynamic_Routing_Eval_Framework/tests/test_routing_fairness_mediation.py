import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import random
import unittest

import numpy as np
import torch

from daqr.algorithms.base_bandit import Oracle
from daqr.algorithms.predictive_bandits import iCEpochGreedyNeuralUCB
from daqr.config.experiment_config import ExperimentConfiguration
from daqr.core.routing_fairness_mediator import RoutingFairnessMediator


class RoutingFairnessMediationTest(unittest.TestCase):
    def test_mediator_does_not_select_unobserved_unavailable_or_low_service_routes(self):
        mediator = RoutingFairnessMediator()
        scores = [0.9, 0.89, 0.6, 0.91]
        selections = [18, 4, 2, 0]
        self.assertEqual(mediator.select_route(0, scores, selections, [0, 1, 2, 3]), 1)
        self.assertEqual(mediator.select_route(0, scores, selections, [0, 2, 3]), 0)
        self.assertEqual(mediator.select_route(2, scores, [18, 4, 2, 1], [0, 1, 2]), 2)

    def test_actual_routing_loop_balances_comparable_routes_without_losing_reward(self):
        baseline, mediated = self.disruption_trial()
        baseline_gap, baseline_reward = baseline
        mediated_gap, mediated_reward = mediated
        self.assertLess(mediated_gap, baseline_gap)
        self.assertAlmostEqual(mediated_reward, baseline_reward)

    def test_mediator_leaves_policy_exploration_unchanged(self):
        def unexpected_mediation(*_args):
            self.fail('Fairness mediation must not change exploration')

        policy = SimpleNamespace(group_counts=[1, 1], group_rewards=[0, 0], num_groups=2,
            epoch_selector=SimpleNamespace(pickArm=lambda **_kwargs: 1),
            configs=SimpleNamespace(routing_fairness_mediator=SimpleNamespace(select_route=unexpected_mediation)))
        route, probabilities = iCEpochGreedyNeuralUCB.select_group(policy, frame=0)
        self.assertEqual(route, 1)
        np.testing.assert_array_equal(probabilities, [0.5, 0.5])

    def test_native_pipeline_pilot(self):
        notebook = Path(__file__).resolve().parents[1] / 'notebooks' / 'Routing_Fairness_Mediation_Pilot.ipynb'
        namespace = {}
        for cell in json.loads(notebook.read_bytes())['cells']:
            if cell['cell_type'] == 'code':
                exec(compile(''.join(cell['source']), f"{notebook.name}:{cell['id']}", 'exec'), namespace)
        self.assertEqual(set(namespace['pilot_results']), {'none', 'stochastic'})
        for result in namespace['pilot_results'].values():
            self.assertEqual(set(result), {'control', 'mediated'})

    @staticmethod
    def disruption_trial():
        frames = 64
        contexts = [[np.array([1.0])], [np.array([1.0])]]
        rewards = [[1.0], [1.0]]
        availability = np.ones((frames, 2), dtype=np.int8)
        availability[::8] = 0
        outcomes = []
        with TemporaryDirectory(prefix='routing-mediation-test-') as directory:
            for mediator in (None, RoutingFairnessMediator()):
                random.seed(17)
                np.random.seed(17)
                torch.manual_seed(17)
                oracle = Oracle.__new__(Oracle)
                oracle.optimal_actions = [(0, 0, 1.0)]
                config = SimpleNamespace(overwrite=False, scale=1, dir=directory, day_str='test',
                    algorithm_configs=ExperimentConfiguration.default_algorithm_configs(100),
                    backup_mgr=SimpleNamespace(mode='local',
                        quantum_data_paths={'obj': {'model_state': {'local': Path(directory)}}}),
                    base_model=oracle,
                    resume_obj=lambda _model: False, can_resume=lambda _model: False,
                    routing_fairness_mediator=mediator)
                model = iCEpochGreedyNeuralUCB(config, contexts, rewards, frames, availability, frames)
                model.group_counts = [21, 21]
                model.group_rewards = [20, 20]
                model.run(availability)
                result = model.get_results()
                counts = np.bincount([route for route, _ in result['path_action_list']], minlength=2)
                outcomes.append((int(np.ptp(counts)), result['final_reward']))
        return tuple(outcomes)
