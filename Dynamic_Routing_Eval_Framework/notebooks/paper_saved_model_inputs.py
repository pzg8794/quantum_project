"""Restore missing native runner inputs from source-bound original model states."""

from ast import literal_eval
from copy import copy, deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
import pickle

import numpy as np

from daqr.config.gd_backup_manager import GoogleDriveBackupManager
from daqr.core.recorded_environment import RecordedQuantumEnvironment
from evaluator_derived_results import read_completed_result
from p159_reverse_launcher import LocalTemplateReader, replay_saved_rewards, stage_model_bytes


def verify_original_model(payload, saved, *, model, frames, allocator, threat, scaled_capacity):
    attrs = payload.get('key_attrs', {})
    if (payload.get('id') != model or payload.get('frame_number') != frames
            or payload.get('capacity') != scaled_capacity or payload.get('allocator_id') != allocator
            or attrs.get('actk_type') != threat or model not in saved):
        raise ValueError('Original model input belongs to another saved experiment')
    original = saved[model]
    if original['frames_count'] != frames or original['attack_type'] != threat:
        raise ValueError('Original result schedule differs from the model input')
    for field, result_field in (('path_action_list', 'path_action_list'),
                                ('reward_list_total', 'reward_list'), ('regret_list', 'regret_list')):
        if len(payload.get(field, ())) != frames or not np.array_equal(
                payload[field], original['model_results'][result_field]):
            raise ValueError('Original model and saved result histories differ')
    if payload.get('total_reward') != original['final_reward']:
        raise ValueError('Original model and saved final reward differ')
    contexts, rewards, availability = payload['X_n'], payload['reward_list'], np.asarray(payload['attack_list'])
    if (len(contexts) != len(rewards) or availability.shape != (frames, len(rewards))
            or not np.isin(availability, (0, 1)).all()
            or any(len(group) != len(values) for group, values in zip(contexts, rewards))):
        raise ValueError('Original routing pool or attack realization is incomplete')
    replay_saved_rewards(saved, rewards, availability)
    return contexts, rewards, availability


class SavedModelInputRecovery:
    def __init__(self, workflow, pointer_index, directory):
        self.workflow, self.index_path, self.directory = workflow, Path(pointer_index), Path(directory)
        source = json.loads(self.index_path.read_bytes())
        self.cases = {(case['cohort'], case['key']): case for case in source['cases']}
        self.templates, self.drive = {}, None
        self.directory.mkdir(parents=True, exist_ok=True)

    def state_path(self, snapshot, key):
        digest = snapshot.experiments[key]['recoveredState']['sha256']
        return self.directory / f'{snapshot.identity["cohort"]}-{key.replace("/", "-")}-{digest}.runner.pkl'

    def _model_bytes(self, reference):
        paths = [self.index_path.parent / (reference['fileId'] + '-' + reference['filename']),
                 self.directory / (reference['sha256'] + '.model.pkl')]
        path = next((candidate for candidate in paths if candidate.is_file()), paths[-1])
        if not path.is_file():
            if self.drive is None:
                self.drive = GoogleDriveBackupManager.pipeline_creation_drive_service()
            body = self.drive.files().get_media(fileId=reference['fileId'], supportsAllDrives=True).execute(num_retries=3)
            if len(body) != reference['size'] or sha256(body).hexdigest() != reference['sha256']:
                raise ValueError('Original model input failed source byte/hash verification')
            stage_model_bytes(path, body)
        body = path.read_bytes()
        if len(body) != reference['size'] or sha256(body).hexdigest() != reference['sha256']:
            raise ValueError('Cached original model input differs from its source receipt')
        return body

    def recover(self, snapshot, key):
        record, cohort = snapshot.experiments[key], snapshot.identity['cohort']
        allocator, threat, position = key.split('/')
        position = int(position)
        schedule, plan = self.workflow['settings'], self.workflow['plan']
        frames = schedule['base_frames'] + (position - 1) * schedule['frame_step']
        replay = 'Tb' if cohort.endswith('Tb') else 'T'
        scale = float(cohort[1:-len(replay)])
        capacity = schedule['base_frames'] if replay == 'Tb' else frames
        case = self.cases.get((cohort, key))
        if (not case or case['sourceEvaluatorSha256'] != record['source']['evaluatorSha256']
                or case['sourceEvaluatorFileId'] != record['source']['evaluatorFileId']
                or case['frames'] != frames or case['scale'] != scale
                or case['capacity'] != int(capacity * scale)):
            raise ValueError('Source-bound original model input is not registered for this experiment')
        archived = read_completed_result(snapshot, key, pipeline=record['source']['pipeline'],
            set_id=f'{allocator}:{replay}:{format(scale, "g")}', threat=threat, position=position,
            frames=frames, models=plan['models'])
        saved = archived['results']
        cached = self.state_path(snapshot, key)
        if cached.is_file():
            body = cached.read_bytes()
            checkpoint = LocalTemplateReader(io.BytesIO(body)).load()
            reference = checkpoint['reconstruction']['originalModelState']
            candidates = [item for entries in case['candidates'].values() for item in entries]
            if (reference not in candidates or checkpoint['reconstruction']['source'] != record['recoveredState']['sha256']
                    or checkpoint['id'] != position or checkpoint['frames_count'] != frames):
                raise ValueError('Cached recovered runner does not bind to the original input')
            replay_saved_rewards(saved, checkpoint['environment'].reward_list,
                                 checkpoint['environment'].generate_attack_pattern())
            for name, result in saved.items():
                if any(not np.array_equal(result['model_results'][field], checkpoint['results'][name]['model_results'][field])
                       for field in ('path_action_list', 'reward_list', 'regret_list')):
                    raise ValueError('Cached runner changed an original model history')
            return body
        model, reference, payload, inputs = None, None, None, None
        errors = []
        for name in dict.fromkeys(['Oracle', *plan['models']]):
            for candidate in case['candidates'].get(name, ()):
                try:
                    original = LocalTemplateReader(io.BytesIO(self._model_bytes(candidate))).load()
                    checked = verify_original_model(original, saved, model=name, frames=frames,
                        allocator=allocator, threat=threat, scaled_capacity=int(capacity * scale))
                except (ValueError, KeyError) as error:
                    errors.append(str(error))
                    continue
                model, reference, payload, inputs = name, candidate, original, checked
                break
            if inputs is not None:
                break
        if inputs is None:
            raise ValueError('No original model input matches all saved histories: ' + '; '.join(errors))
        template_identity = (cohort, allocator)
        if template_identity not in self.templates:
            template_key = next((candidate for candidate, entry in reversed(list(snapshot.experiments.items()))
                                 if candidate.split('/')[0] == allocator and entry.get('state')), None)
            if template_key is None:
                raise ValueError('Same-cohort native configuration is unavailable')
            body = snapshot.read(template_key, 'state')
            self.templates[template_identity] = (LocalTemplateReader(io.BytesIO(body)).load(),
                                                 snapshot.experiments[template_key]['state']['sha256'])
        template, config_sha = self.templates[template_identity]
        config = copy(template['configs'])
        if config.scale != scale or config.base_capacity != (replay == 'Tb'):
            raise ValueError('Native configuration belongs to another cohort')
        config.attack_type = threat
        config.set_attack_strategy(threat, attack_rate=config.attack_rate, attack_intensity=config.attack_intensity)
        contexts, rewards, availability = inputs
        attrs = payload['key_attrs']
        caps = tuple(literal_eval(attrs['qubit_capacities']))
        physics = deepcopy(template['physics_params'])
        environment = RecordedQuantumEnvironment(availability=availability, attack=config.attack_strategy,
            qubit_capacities=caps, frame_length=frames,
            seed=int(saved[model]['seed']) - config.algorithm_configs[model]['seed_offset'],
            entanglement_success_factor=float(attrs['entanglement_success_factor']),
            **{**physics, 'external_contexts': deepcopy(contexts), 'external_rewards': deepcopy(rewards)})
        environment.allocator = config.allocator
        seed, = {int(result['seed']) - config.algorithm_configs[name]['seed_offset'] for name, result in saved.items()}
        config.environment, config.physics_params = environment, physics
        config.base_model, config.registry_autosave, config.overwrite = None, False, False
        config._env_params = dict(template['configs']._env_params or {}, seed=seed, frame_length=frames,
            qubit_capacities=caps, external_contexts=contexts, external_rewards=rewards,
            actk_type=threat, env_type=config.env_type)
        checkpoint = dict(id=position, allocator_id=allocator, frames_count=frames, is_complete=True,
            experiment_seed=seed, capacity=capacity, cap_id=int(capacity * scale), configs=config,
            environment=environment, physics_params=physics, results=saved, winner=archived['winner'],
            key_attrs=config.get_key_attrs(), algorithm_configs=template['algorithm_configs'],
            reconstruction=dict(source=record['recoveredState']['sha256'], originalModelState=reference,
                configurationSourceSha256=config_sha, originalModel=model,
                modelStates='original-model-inputs-and-completed-histories', verifiedRewardFrames=frames * len(saved)))
        body = pickle.dumps(checkpoint, protocol=pickle.HIGHEST_PROTOCOL)
        stage_model_bytes(cached, body)
        return body

    def cleanup_verified(self, snapshot, key, model):
        record = snapshot.experiments[key]
        state, addition = record.get('state', {}), record.get('modelResults', {}).get(model, {})
        cached = self.state_path(snapshot, key)
        if (state.get('reconstructedFrom') != record['recoveredState']['sha256']
                or addition.get('stateSha256') != state.get('sha256') or not cached.is_file()):
            return
        body = cached.read_bytes()
        if sha256(body).hexdigest() != state['sha256']:
            raise ValueError('Recovered input differs from its verified published copy')
        checkpoint = LocalTemplateReader(io.BytesIO(body)).load()
        reference = checkpoint['reconstruction']['originalModelState']
        original = self.directory / (reference['sha256'] + '.model.pkl')
        if original.is_file() and sha256(original.read_bytes()).hexdigest() == reference['sha256']:
            original.unlink()
        cached.unlink()
