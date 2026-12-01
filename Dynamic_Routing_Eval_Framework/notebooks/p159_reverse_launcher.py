"""Run the two trailing Pipeline 159 allocator rows, without status publication."""

import ast
import base64
from contextlib import redirect_stderr, redirect_stdout
from copy import copy, deepcopy
from concurrent.futures import ThreadPoolExecutor
from importlib.util import module_from_spec, spec_from_file_location
from itertools import product
from operator import index
import fcntl
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import pickle
import re
import shutil
import sys
import tempfile
import time
from urllib.error import HTTPError


PIPELINE = 'Pipeline_159'
KEY = 'pipeline-159'
EXECUTION = 'p159-from-p155-34fa18cab8194b50'
ROWS = ('ThompsonSampling', 'Dynamic')
LEGACY_MANIFEST_SHA = 'a9986c7a4a55f1dead4e9b86f4522e71fceeda0315eeb0ea9337b9f005303516'


def reverse_scopes(plan):
    return [(allocator, cohort) for allocator in reversed(plan['allocators']) if allocator in ROWS
            for cohort in reversed(plan['cohorts'])]


def ahead_of_forward(plan, runtime, allocator, cohort):
    active = (runtime.get('allocator'), runtime.get('cohort'))
    if runtime.get('state') != 'running':
        return True
    updated = runtime['updated']
    if not 0 <= time.time() - updated <= runtime.get('heartbeatTimeout', 180):
        return False
    ordered = [(name, group) for name in plan['allocators'] for group in plan['cohorts']]
    return (active in ordered and active[1] != cohort
            and ordered.index((allocator, cohort)) > ordered.index(active) + 1)


def profiles_from(notebook):
    cell = next(cell for cell in json.loads(notebook.read_text())['cells'] if cell.get('id') == 'profiles')
    assignment = ast.parse(''.join(cell['source'])).body[0]
    literal = ast.literal_eval(assignment.value.args[0].args[0].args[0])
    return json.loads(gzip.decompress(base64.b64decode(literal)))


def restore(snapshot, allocator, threat, position, frames, models, decode_result):
    key = f'{allocator}/{threat}/{position}'
    entry = snapshot.experiments[key]
    if entry.get('state'):
        payload = pickle.loads(snapshot.read(key, 'state'))
        if payload['id'] != position or not payload['is_complete'] or payload['frames_count'] != frames:
            raise ValueError(f'Invalid runner identity: {key}')
        row = dict(results=payload['results'], winner=payload.get('winner'), exp_id=position)
    else:
        cohort = re.fullmatch(r'S(1|1\.5|2)(Tb?)', snapshot.identity['cohort'])
        row = decode_result(snapshot, key, pipeline=entry['source']['pipeline'],
                            set_id=f'{allocator}:{cohort[2]}:{cohort[1]}', threat=threat,
                            position=position, frames=frames, models=models)
    if set(row['results']) != set(models) or any(
            result.get('error') or result['frames_count'] != frames
            or not math.isfinite(float(result['final_reward'])) for result in row['results'].values()):
        raise ValueError(f'Invalid saved model results: {key}')
    return row


def model_result(snapshot, key, model, state_sha, body):
    from evaluator_derived_results import ResultUnpickler

    with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
        payload = ResultUnpickler(stream).load()
    expected = {**snapshot.identity, 'key': key, 'model': model, 'checkpoint_sha256': state_sha}
    result = payload['result']
    if any(payload.get(field) != value for field, value in expected.items()):
        raise ValueError('Model result is for a different pinned experiment')
    frames = result['frames_count']
    if (result.get('algorithm') != model or result.get('error') or frames < 1
            or not math.isfinite(result['final_reward']) or any(
                len(result['model_results'][field]) != frames
                for field in ('path_action_list', 'reward_list', 'regret_list'))):
        raise ValueError('Incomplete model result')
    return result


def publish_model_batch(store, snapshot, additions, *, reconstructed=None):
    from cohort_run_publication import RunCohort

    if not additions and not reconstructed:
        return snapshot
    run = store.open_run(**snapshot.identity)
    if run.prior != snapshot.prior:
        raise ValueError('Cohort pin changed during model completion')
    if run.head != snapshot.head:
        pending = {(key, name): body for key, name, _sha, body in additions}
        original = {key: {field: value for field, value in row.items() if field != 'modelResults'}
                    for key, row in snapshot.experiments.items()}
        current = {key: {field: value for field, value in row.items() if field != 'modelResults'}
                   for key, row in run.experiments.items()}
        for key, body in (reconstructed or {}).items():
            reference = RunCohort.reconstructed_state(key, original[key]['recoveredState'], body)
            if 'state' not in original[key] and current[key].get('state') == reference:
                if run.read(key, 'state') != body:
                    raise ValueError('Unpublished reconstructed runner differs from staging')
                del current[key]['state']
        if current != original:
            raise ValueError('Cohort has unrelated unpublished work')
        for key, row in run.experiments.items():
            pinned = snapshot.experiments[key].get('modelResults', {})
            supplements = row.get('modelResults', {})
            if any(supplements.get(name) != item for name, item in pinned.items()):
                raise ValueError('An existing model result changed')
            for name in supplements.keys() - pinned.keys():
                if (key, name) not in pending or run.read_model_addition(key, name) != pending[key, name]:
                    raise ValueError('Cohort has unverified unpublished model results')
    run.save_model_additions(additions, reconstructed=reconstructed)
    run.publish()
    published = store.open_published(**snapshot.identity)
    for key, body in (reconstructed or {}).items():
        if published.read(key, 'state') != body:
            raise ValueError('Published reconstructed runner differs from staging')
    for key, name, state_sha, body in additions:
        observed = published.read_model_addition(key, name)
        if observed != body:
            raise ValueError(f'{key}/{name}: published result differs from staging')
        model_result(published, key, name, state_sha, observed)
    return published


def display_new_model_results(checkpoint, saved_additions, new_results):
    from daqr.evaluation.experiment_runner import QuantumExperimentRunner
    from daqr.evaluation.multi_run_evaluator import MultiRunEvaluator

    configs = copy(checkpoint['configs'])
    configs.environment = checkpoint['environment']
    evaluator = MultiRunEvaluator.__new__(MultiRunEvaluator)
    evaluator.configs = configs
    evaluator.frames_count = checkpoint['frames_count']

    results = dict(checkpoint['results'])
    oracle_reward = results['Oracle']['final_reward']
    for name, result in {**saved_additions, **new_results}.items():
        efficiency = 100 * (result['final_reward'] / oracle_reward) if oracle_reward > 0 else 0
        retries = result.get('retries', 0)
        threshold = configs.thresholds.get(name, {}).get('stochastic', 0.50)
        results[name] = {
            **result,
            'efficiency': result.get('efficiency', efficiency),
            'gap': result.get('gap', 100 - efficiency),
            'failed_attempts': result.get('failed_attempts', dict(
                total=retries + result.get('zero_reward_retries', 0), failed=retries, threshold=threshold)),
        }
    position = int(checkpoint['id'])
    winner = QuantumExperimentRunner.calculate_experiment_winner(results)
    evaluator.display_run_results(position, {position: dict(results=results, winner=winner)},
                                  int(checkpoint['capacity'] * configs.scale))


class UnusedCloudCredential:
    def __new__(cls, *args, **kwargs):
        return super().__new__(cls)

    def __setstate__(self, state):
        pass


class LocalTemplateReader(pickle.Unpickler):
    def find_class(self, module, name):
        if module.startswith(('google.auth.', 'google.oauth2.')):
            return UnusedCloudCredential
        return super().find_class(module, name)


def legacy_template(snapshot, key, templates, plan):
    latest_key = key.rsplit('/', 1)[0] + f"/{plan['runs']}"
    if latest_key not in templates:
        allocator = key.split('/')[0]
        latest = LocalTemplateReader(io.BytesIO(snapshot.read(latest_key, 'state'))).load()
        if (not latest['is_complete'] or latest['id'] != plan['runs']
                or latest['allocator_id'] != allocator or set(latest['results']) != set(plan['models'])):
            raise ValueError('Configuration source does not match this saved cohort')
        templates[latest_key] = (latest['configs'], latest['capacity'], latest['frames_count'],
                                 latest['environment'].attack_rate)
    return latest_key, templates[latest_key]


def restore_legacy_config(snapshot, key, checkpoint, templates, plan):
    allocator, threat, position = key.split('/')
    latest_key, (source, source_capacity, source_frames, effective_attack_rate) = legacy_template(
        snapshot, key, templates, plan)
    environment = checkpoint['environment']
    attrs = checkpoint['key_attrs']
    cohort = re.fullmatch(r'S(1|1\.5|2)(Tb?)', snapshot.identity['cohort'])
    frames = checkpoint['frames_count']
    capacity = source_capacity if source.base_capacity else frames
    if (cohort is None or source.scale != float(cohort[1]) or source.base_capacity != (cohort[2] == 'Tb')
            or source.attack_type != threat or str(source.allocator) != allocator
            or str(environment.allocator) != allocator or attrs['actk_type'] != threat
            or attrs['env_type'] != source.env_type
            or (threat != 'none' and environment.attack_rate != effective_attack_rate)
            or environment.frame_length != frames or int(attrs['frame_length']) != frames or frames >= source_frames
            or checkpoint['capacity'] != capacity or checkpoint['cap_id'] != int(capacity * source.scale)):
        raise ValueError('Original environment does not match the verified configuration source')
    for name in plan['models']:
        result = checkpoint['results'][name]
        algorithm = checkpoint['algorithm_configs'][name]
        if (result.get('error') or result['attack_type'] != threat or result['frames_count'] != frames
                or result['seed'] != checkpoint['experiment_seed'] + algorithm['seed_offset']
                or algorithm['seed_offset'] != source.algorithm_configs[name]['seed_offset']):
            raise ValueError(f'Original model settings do not match the saved experiment: {name}')
    config = copy(source)
    config.environment = environment
    config.allocator = environment.allocator
    config.attack_strategy = environment.attack
    config.physics_params = checkpoint['physics_params']
    config._env_params = None
    config.runs = int(attrs.get('runs', position))
    bind_saved_oracle(checkpoint, config)
    return config, snapshot.experiments[latest_key]['state']['sha256']


def bind_saved_oracle(checkpoint, config):
    from daqr.algorithms.base_bandit import Oracle

    frames, environment = checkpoint['frames_count'], checkpoint['environment']
    oracle_results = checkpoint['results']['Oracle']['model_results']
    decisions, rewards = oracle_results['path_action_list'], oracle_results['reward_list']
    if not frames or len(decisions) != frames or len(rewards) != frames:
        raise ValueError('Saved Oracle history does not match the experiment length')
    oracle_path, oracle_action = map(index, decisions[0])
    reward_functions = environment.get_environment_info()['reward_functions']
    if (not 0 <= oracle_path < len(reward_functions)
            or not 0 <= oracle_action < len(reward_functions[oracle_path])
            or not math.isfinite(rewards[0])):
        raise ValueError('Saved Oracle decision does not match the original action space')
    config.base_model = Oracle.__new__(Oracle)
    config.base_model.optimal_actions = [(oracle_path, oracle_action, rewards[0])]


def replay_saved_rewards(saved, rewards, mask):
    import numpy as np

    for name, result in saved.items():
        history = result['model_results']
        decisions = np.asarray(history['path_action_list'], dtype=int)
        if decisions.shape != (len(mask), 2) or (decisions < 0).any():
            raise ValueError(f'Incomplete saved decisions for {name}')
        trace = np.cumsum([rewards[route][arm] * mask[frame, route]
                           for frame, (route, arm) in enumerate(decisions)])
        if not np.array_equal(trace, history['reward_list']) or trace[-1] != result['final_reward']:
            raise ValueError(f'Original reward trace not reproduced for {name}')


def exact_random_allocation(saved, mask, tables):
    import numpy as np

    paths, arms, deltas, available = [], [], [], []
    for result in saved.values():
        history = result['model_results']
        routes, actions = np.asarray(history['path_action_list'], dtype=int).T
        paths.append(routes)
        arms.append(actions)
        deltas.append(np.diff(history['reward_list'], prepend=0.0))
        available.append(mask[np.arange(len(mask)), routes].astype(bool))
    paths, arms, deltas, available = map(np.concatenate, (paths, arms, deltas, available))
    if np.any(np.abs(deltas[~available]) > 1e-10):
        raise ValueError('Original Random attack realization was not reproduced')
    choices = []
    for route in range(mask.shape[1]):
        selected = paths == route
        samples = selected & available
        max_arm = arms[selected].max(initial=-1)
        choices.append([capacity for capacity, rewards in tables.items()
                        if max_arm < len(rewards[route])
                        and np.allclose(rewards[route][arms[samples]], deltas[samples],
                                        rtol=0, atol=1e-10)])
    matched = []
    for caps in product(*choices):
        if sum(caps) != 35:
            continue
        try:
            replay_saved_rewards(saved, [tables[value][route] for route, value in enumerate(caps)], mask)
        except ValueError:
            continue
        matched.append(caps)
        if len(matched) > 1:
            break
    if len(matched) != 1:
        raise ValueError('Random allocation is not uniquely supported by the original reward histories')
    return matched[0]


def random_reward_tables(legacy, legacy_profile, templates):
    import numpy as np

    if 'random_reward_tables' not in templates:
        tables = {}
        for capacity in range(1, 33):
            env = legacy.QuantumEnvironment.__new__(legacy.QuantumEnvironment)
            env.qubit_capacities = (capacity,) * 4
            env.entanglement_success_factor = legacy_profile['physics_params']['entanglement_success_factor']
            env.contexts = env._generate_contexts()
            tables[capacity] = [np.asarray(arms) for arms in env._calculate_path_rewards()]
        templates['random_reward_tables'] = tables
    return templates['random_reward_tables']


def archived_attack_runtime(legacy_profile, templates):
    if 'archived_attack_runtime' not in templates:
        runtime = legacy_profile['runtime']
        manifest = json.loads((runtime.parent / 'runtime-manifest.json').read_bytes())
        relative = 'daqr/core/attack_strategy.py'
        path = runtime / relative
        if hashlib.sha256(path.read_bytes()).hexdigest() != manifest[relative]:
            raise ValueError('Original attack runtime differs from its manifest')
        spec = spec_from_file_location('p159_archived_attack_strategy', path)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        templates['archived_attack_runtime'] = module
    return templates['archived_attack_runtime']


def reconstruct_runner(snapshot, key, plan, schedule, templates, legacy_profile, runner_replay_index=None):
    import numpy as np
    import original_legacy_allocator as allocators
    import original_legacy_environment as legacy
    from daqr.config.experiment_config import ExperimentConfiguration
    from daqr.core import attack_strategy, network_environment
    from evaluator_derived_results import read_completed_result

    allocator, threat, position = key.split('/')
    position = int(position)
    cohort = snapshot.identity['cohort']
    replay = 'Tb' if cohort.endswith('Tb') else 'T'
    scale = cohort[1:-len(replay)]
    frames = schedule['base_frames'] + (position - 1) * schedule['frame_step']
    record = snapshot.experiments[key]
    row = read_completed_result(snapshot, key, pipeline=record['source']['pipeline'],
        set_id=f'{allocator}:{replay}:{scale}', threat=threat, position=position, frames=frames,
        models=plan['models'])
    _, (config, base_capacity, _, _) = legacy_template(snapshot, key, templates, plan)
    saved = row['results']
    algorithms = config.algorithm_configs
    seed, = {index(result['seed']) - algorithms[name]['seed_offset'] for name, result in saved.items()}

    settings = legacy_profile['threatSettings'][threat]
    strategy = settings['attackConstructor']
    attack = getattr(legacy, strategy['class'])(**strategy['kwargs'])
    allocation_source = None
    history_sha = record['recoveredState']['sha256']
    replay_entry = (runner_replay_index or {}).get(cohort, {}).get(key)
    if allocator == 'Random' or replay_entry:
        allocation_source = {'rewardHistorySha256': history_sha}
        factor = legacy_profile['physics_params']['entanglement_success_factor']
        if replay_entry:
            if replay_entry['rewardHistorySha256'] != history_sha:
                raise ValueError('Runner replay recipe belongs to a different result artifact')
            attack_runtime = replay_entry.get('attackRuntime', 'archive')
            if attack_runtime == 'archive':
                selected = archived_attack_runtime(legacy_profile, templates)
                attack = getattr(selected, strategy['class'])(
                    **({'attack_rate': strategy['kwargs']['attack_rate']} if threat != 'none' else {}))
            elif attack_runtime != 'legacy':
                raise ValueError('Unrecognized verified replay runtime')
            factor = replay_entry['entanglementSuccessFactor']
        mask = attack.generate(np.random.default_rng(seed), frames, 4)
        if replay_entry:
            if hashlib.sha256(np.asarray(mask, dtype=np.int8).tobytes()).hexdigest() != replay_entry['attackMaskSha256']:
                raise ValueError('Original runner attack realization differs from the verified replay')
            caps = tuple(replay_entry['qubitCapacities'])
            allocation_source.update(replay_entry)
        else:
            caps = exact_random_allocation(saved, mask, random_reward_tables(legacy, legacy_profile, templates))
        original = legacy.QuantumEnvironment(attack=attack, qubit_capacities=caps, seed=seed,
            frame_length=frames, entanglement_success_factor=factor)
    else:
        allocator_class = {'Default': 'QubitAllocator', 'Dynamic': 'DynamicQubitAllocator',
                           'ThompsonSampling': 'ThompsonSamplingAllocator'}[allocator]
        original = getattr(legacy, settings['environmentClass'])(
            attack=attack, allocator=getattr(allocators, allocator_class)(), seed=seed, frame_length=frames)
        mask = original.generate_attack_pattern()
    rewards = original.reward_list
    try:
        replay_saved_rewards(saved, rewards, mask)
    except ValueError:
        if allocator == 'Random' or replay_entry:
            raise
        archived = archived_attack_runtime(legacy_profile, templates)
        attack = getattr(archived, strategy['class'])(
            **({'attack_rate': strategy['kwargs']['attack_rate']} if threat != 'none' else {}))
        mask = np.asarray(attack.generate(np.random.default_rng(seed), frames, 4), dtype=np.int8)
        tables = random_reward_tables(legacy,
            dict(legacy_profile, physics_params={'entanglement_success_factor': 100}),
            templates.setdefault('archive_reward_tables', {}))
        caps = exact_random_allocation(saved, mask, tables)
        original = legacy.QuantumEnvironment(attack=attack, qubit_capacities=caps, seed=seed,
            frame_length=frames, entanglement_success_factor=100)
        rewards = original.reward_list
        replay_saved_rewards(saved, rewards, mask)
        allocation_source = dict(rewardHistorySha256=history_sha, qubitCapacities=caps,
            entanglementSuccessFactor=100, attackRuntime='archive',
            attackMaskSha256=hashlib.sha256(mask.tobytes()).hexdigest())

    native = getattr(network_environment, settings['environmentClass'])
    environment = native.__new__(native)
    native_attack = (attack_strategy.NoAttack() if threat == 'none'
                     else getattr(attack_strategy, strategy['class'])(attack_rate=attack.attack_rate))
    network_environment.QuantumEnvironment.__init__(environment, attack=native_attack,
        qubit_capacities=original.qubit_capacities, frame_length=frames, seed=seed,
        external_contexts=original.contexts, external_rewards=rewards,
        entanglement_success_factor=original.entanglement_success_factor)
    environment.allocator = copy(config.allocator)
    mask = np.asarray(mask, dtype=np.int8)
    mask.setflags(write=False)
    if threat == 'stochastic':
        environment._attack_mask = mask
    elif threat != 'none':
        environment.attack_pattern = mask

    capacity = base_capacity if replay == 'Tb' else frames
    checkpoint = dict(id=position, allocator_id=allocator, frames_count=frames, is_complete=True,
        experiment_seed=seed, capacity=capacity, cap_id=int(capacity * float(scale)),
        key_attrs=dict(actk_type=threat, env_type=config.env_type, frame_length=str(frames),
                       qubit_capacities=str(environment.qubit_capacities),
                       entanglement_success_factor=str(environment.entanglement_success_factor),
                       runs=str(position)),
        environment=environment, results=saved, winner=row['winner'],
        algorithm_configs={**ExperimentConfiguration.default_algorithm_configs(config.seed_offset), **algorithms},
        physics_params=dict(entanglement_success_factor=environment.entanglement_success_factor),
        reconstruction=dict(source=record['recoveredState']['sha256'], legacyManifest=LEGACY_MANIFEST_SHA))
    if allocation_source:
        checkpoint['allocationSource'] = allocation_source
    return checkpoint


def load_legacy_profile(runtime):
    from daqr.pipeline.recovery import load_compatibility

    load_compatibility(runtime, LEGACY_MANIFEST_SHA)
    manifest = json.loads((runtime.parent / 'runtime-manifest.json').read_bytes())
    path = runtime / 'ORIGINAL-NATIVE-PROFILE.json'
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest[path.name]:
        raise ValueError('Legacy environment profile differs from its manifest')
    return {**json.loads(raw), 'runtime': runtime}


def stage_model_bytes(path, body):
    with tempfile.NamedTemporaryFile(dir=path.parent) as output:
        output.write(body)
        output.flush()
        if Path(output.name).read_bytes() != body:
            raise OSError('Staged result readback differs')
        os.link(output.name, path)


def claim_backfill_ref(store, execution, cohort, key, head):
    from daqr.config.experiment_reservations import claim_experiment

    return claim_experiment(store, dict(pipeline=KEY, execution=execution, cohort=cohort), key, head)


def release_backfill_ref(store, ref):
    from daqr.config.experiment_reservations import release_experiment

    try:
        release_experiment(store, ref)
    except Exception as error:
        print(f'{ref}: reservation cleanup pending — {error}', file=sys.stderr, flush=True)


def github_rate_backoff(request):
    def send(*args, **kwargs):
        for attempt in range(4):
            try:
                return request(*args, **kwargs)
            except HTTPError as error:
                headers = error.headers
                retry_after = headers.get('Retry-After')
                exhausted = headers.get('X-RateLimit-Remaining') == '0'
                reset = headers.get('X-RateLimit-Reset')
                if attempt == 3 or error.code not in (403, 429) or not (
                        retry_after or (exhausted and reset) or error.code == 429):
                    raise
                delay = max(int(retry_after or 0), int(reset) - time.time() if exhausted and reset else 0, 15)
                print(f'GitHub rate limited; keeping staged work and waiting {int(delay)}s', file=sys.stderr,
                      flush=True)
                time.sleep(delay + 2 + os.getpid() % 11)
    return send


def complete_models(options):
    from cohort_run_publication import SharedCohortStore
    from daqr.config.experiment_config import ExperimentConfiguration
    from daqr.config.local_backup_manager import LocalBackupManager
    from daqr.config.tae_workflow import WorkflowStore
    from daqr.evaluation.experiment_runner import QuantumExperimentRunner
    from p155_causal_history import CausalExperimentConfiguration

    _, _, workflow = WorkflowStore().load(PIPELINE)
    binding, plan = workflow['executionBinding'], workflow['plan']
    execution = binding['executionId']
    if execution != EXECUTION:
        raise ValueError('Pipeline 159 is bound to a different execution')
    names = tuple(dict.fromkeys(options.models))
    retry_zero_reward = getattr(options, 'retry_zero_reward', False)
    unknown = set(names) - ExperimentConfiguration.default_algorithm_configs(100).keys()
    if unknown:
        raise ValueError(f'Unregistered models: {sorted(unknown)}')
    parallel_resume = getattr(options, 'parallel_resume', False)
    if parallel_resume:
        class ParallelCohortStore(SharedCohortStore):
            _api = github_rate_backoff(SharedCohortStore._api)
        store = ParallelCohortStore()
    else:
        store = SharedCohortStore()
    runtime = getattr(options, 'legacy_runtime', None)
    legacy_profile = load_legacy_profile(runtime.resolve()) if runtime else None
    replay_file = getattr(options, 'runner_replay_index', None)
    runner_replay_index = json.loads(replay_file.read_bytes()) if replay_file else None
    allocator_filter = getattr(options, 'allocator', None)
    existing_work = getattr(options, 'existing_work', None)
    held = json.loads(existing_work.read_bytes()) if existing_work else {}
    options.output.mkdir(mode=0o700, exist_ok=True)
    print(f'{PIPELINE} · {execution} · missing-model resume: {", ".join(names)}', flush=True)
    total_verified, total_deferred, total_pending = 0, 0, 0
    cohorts = options.cohort or plan['cohorts']
    staged_cohorts = {path.name.split('-', 1)[0] for path in options.output.glob('*.pkl.gz')}
    for cohort in sorted(cohorts, key=lambda name: name not in staged_cohorts):
        snapshot = store.open_published(KEY, execution, cohort)
        additions, results_only, errors, verified = [], 0, 0, 0
        templates, reconstructed, staged_paths, claimed = {}, {}, {}, {}

        def stage_path(key, name=None):
            record = snapshot.experiments[key]
            state = record.get('state')
            source_sha = (state.get('reconstructedFrom', state['sha256']) if state else
                          record['recoveredState']['sha256'])
            filename = f"{cohort}-{key.replace('/', '-')}-{source_sha[:16]}"
            suffix = '-runner.pkl' if name is None else ('' if len(names) == 1 else f'-{name}') + '.pkl.gz'
            return options.output / (filename + suffix)

        def priority(key):
            record = snapshot.experiments[key]
            staged = (record.get('state') or record.get('recoveredState')) and any(
                stage_path(key, name).is_file() for name in names)
            published = all(name in record.get('modelResults', {}) for name in names)
            order = (hashlib.sha256(f'{os.getpid()}:{key}'.encode()).hexdigest()
                     if parallel_resume else key)
            return (not staged, published, int(key.rsplit('/', 1)[1]), order)

        def publish_staged():
            nonlocal snapshot, verified
            if parallel_resume:
                for _attempt in range(12):
                    publication = claim_backfill_ref(store, execution, cohort, '_publish', snapshot.head)
                    if publication:
                        break
                    time.sleep(2 + (os.getpid() % 7) / 5)
                else:
                    raise RuntimeError('Another backfill instance is publishing; staging retained')
                try:
                    latest = store.open_published(**snapshot.identity)
                    for key, name, _digest, _body in additions:
                        current = latest.experiments[key]
                        if (any(current.get(field) != snapshot.experiments[key].get(field)
                                for field in ('state', 'recoveredState'))
                                or name in current.get('modelResults', {})):
                            raise ValueError(f'{key}: input or model changed during backfill')
                    snapshot = publish_model_batch(store, latest, additions, reconstructed=reconstructed)
                finally:
                    release_backfill_ref(store, publication)
            else:
                snapshot = publish_model_batch(store, snapshot, additions, reconstructed=reconstructed)
            verified += len(additions)
            print(f'{cohort}: {len(additions)} model results verified in Git ({snapshot.head})', flush=True)
            saved_files = [(staged_paths.pop((key, name)), body) for key, name, _digest, body in additions]
            saved_files.extend((stage_path(key), body) for key, body in reconstructed.items())
            for path, body in saved_files:
                try:
                    if path.is_file() and path.read_bytes() == body:
                        path.unlink()
                except OSError as error:
                    print(f'Verified staging cleanup pending: {error}', file=sys.stderr, flush=True)
            additions.clear()
            reconstructed.clear()
            for ref in claimed.values():
                release_backfill_ref(store, ref)
            claimed.clear()

        keys = [options.experiment] if options.experiment else sorted(
            (key for key in snapshot.experiments if not allocator_filter or key.startswith(allocator_filter + '/')),
            key=priority)
        if options.experiment and options.experiment not in snapshot.experiments:
            raise ValueError(f'No pinned experiment: {cohort}/{options.experiment}')
        print(f'{cohort} · {len(keys)} saved experiments · Git pin {snapshot.head}', flush=True)
        publication_deferred = False
        checked_run = snapshot
        for key in keys:
            if options.publish and not publication_deferred and len(additions) >= (3 if parallel_resume else 8):
                try:
                    publish_staged()
                except Exception as error:
                    print(f'{cohort}: publication pending — {type(error).__name__}: {error}; staging retained',
                          file=sys.stderr, flush=True)
                    if not parallel_resume:
                        break
                    publication_deferred = True
            record = snapshot.experiments[key]
            if parallel_resume:
                if all(name in record.get('modelResults', {}) for name in names):
                    verified += len(names)
                    continue
                if key in held.get(cohort, ()) and not (
                        (record.get('state') or record.get('recoveredState'))
                        and any(stage_path(key, name).is_file() for name in names)):
                    continue
            native = record.get('state')
            if not native and (not legacy_profile or not record.get('recoveredState')
                               or (key.startswith('Random/') and allocator_filter != 'Random'
                                   and not parallel_resume)):
                results_only += 1
                continue
            pending, saved_additions = [], {}
            reservation = None
            try:
                if parallel_resume:
                    reservation = claim_backfill_ref(store, execution, cohort, key, snapshot.head)
                    if not reservation:
                        continue
                    branch_ref = f'heads/runs/{KEY}/{execution}/{cohort}'
                    if store.ref(branch_ref) != checked_run.head:
                        checked_run = store.open_run(**snapshot.identity)
                    current = checked_run.experiments[key]
                    if all(name in current.get('modelResults', {}) for name in names):
                        continue
                    if any(current.get(field) != record.get(field) for field in ('state', 'recoveredState')):
                        raise ValueError('Source checkpoint changed; use the next verified pin')
                    print(f'{cohort}/{key}: starting missing-model resume (instance {os.getpid()})', flush=True)
                checkpoint, rebuilt = None, None
                if native:
                    state_sha = native['sha256']
                else:
                    path = stage_path(key)
                    if path.is_file():
                        rebuilt = path.read_bytes()
                        checkpoint = pickle.loads(rebuilt)
                        if checkpoint['reconstruction'] != dict(source=record['recoveredState']['sha256'],
                                                                legacyManifest=LEGACY_MANIFEST_SHA):
                            raise ValueError('Staged reconstruction belongs to a different source')
                    else:
                        checkpoint = reconstruct_runner(snapshot, key, plan, workflow['settings'],
                                                        templates, legacy_profile, runner_replay_index)
                        rebuilt = pickle.dumps(checkpoint, protocol=pickle.HIGHEST_PROTOCOL)
                        stage_model_bytes(path, rebuilt)
                    state_sha = hashlib.sha256(rebuilt).hexdigest()
                for name in names:
                    if name in record.get('modelResults', {}):
                        published_body = snapshot.read_model_addition(key, name)
                        saved_additions[name] = model_result(snapshot, key, name, state_sha, published_body)
                        if retry_zero_reward and QuantumExperimentRunner.zero_reported_reward(
                                saved_additions[name]['final_reward']):
                            raise ValueError('Published zero-displaying reward needs a versioned repair')
                        verified += 1
                        if options.publish:
                            path = stage_path(key, name)
                            try:
                                if path.is_file() and path.read_bytes() == published_body:
                                    path.unlink()
                                path = stage_path(key)
                                if (native.get('reconstructedFrom') and path.is_file()
                                        and hashlib.sha256(path.read_bytes()).hexdigest() == state_sha):
                                    path.unlink()
                            except OSError as error:
                                print(f'Verified staging cleanup pending: {error}', file=sys.stderr, flush=True)
                        continue
                    path = stage_path(key, name)
                    if path.is_file():
                        body = path.read_bytes()
                        result = model_result(snapshot, key, name, state_sha, body)
                        if not retry_zero_reward or not QuantumExperimentRunner.zero_reported_reward(
                                result['final_reward']):
                            saved_additions[name] = result
                            additions.append((key, name, state_sha, body))
                            staged_paths[key, name] = path
                            if rebuilt is not None:
                                reconstructed[key] = rebuilt
                            continue
                        rejected = options.output / 'rejected-zero-reward'
                        rejected.mkdir(mode=0o700, exist_ok=True)
                        digest = hashlib.sha256(body).hexdigest()
                        path.replace(rejected / f'{digest}-{path.name}')
                    pending.append((name, path))
                if not pending:
                    continue
                if checkpoint is None:
                    checkpoint = pickle.loads(snapshot.read(key, 'state'))
                allocator, threat, position = key.split('/')
                if (not checkpoint['is_complete']
                        or (checkpoint['allocator_id'], int(checkpoint['id'])) != (allocator, int(position))
                        or not set(plan['models']).issubset(checkpoint['results'])):
                    raise ValueError('Saved runner identity or original model roster differs')
                remaining = [(name, path) for name, path in pending if name not in checkpoint['results']]
                verified += len(pending) - len(remaining)
                if not remaining:
                    continue
                config = checkpoint.get('configs')
                config_sha = None
                if checkpoint.get('environment') is None:
                    results_only += 1
                    continue
                if config is None:
                    if not checkpoint.get('reconstruction') and not getattr(options, 'restore_legacy_configs', False):
                        results_only += 1
                        continue
                    config, config_sha = restore_legacy_config(snapshot, key, checkpoint, templates, plan)
                    checkpoint['configs'] = config
                else:
                    bind_saved_oracle(checkpoint, config)
                if checkpoint.get('reconstruction'):
                    config.causal_scenario_execution = False
                    config.resume_allow_drive_downloads = False
                    config.attack_rate = checkpoint['environment'].attack_rate
                if config.attack_type != threat:
                    raise ValueError('Saved runner threat differs')
                registry = ExperimentConfiguration.default_algorithm_configs(config.seed_offset)
                registry = {name: registry[name] for name, _path in remaining}
                mask = checkpoint['environment'].get_environment_info()['attack_pattern']
                if callable(getattr(mask, 'open_session', None)):
                    registry = CausalExperimentConfiguration.causal_algorithm_configs(registry)
                with tempfile.TemporaryDirectory(prefix=f'{KEY}-missing-model-') as directory:
                    staging = Path(directory)
                    manager = LocalBackupManager(config.day_str, staging, pipeline_storage=binding['storage'],
                                                 staging_dir=staging)
                    manager.drive = None
                    manager.remote_available = manager.registry_autosave = False
                    manager.mode = 'local'
                    manager.github_checkpoint_search = snapshot.checkpoint_search(key, staging)
                    results = QuantumExperimentRunner.complete_saved_models(
                        checkpoint, registry, manager, retry_zero_reward=retry_zero_reward)
                for name, path in remaining:
                    if name not in results:
                        continue
                    if rebuilt is not None:
                        result = results[name]['model_results']
                        oracle = checkpoint['results']['Oracle']['model_results']['path_action_list'][0]
                        if (result['oracle_path'], result['oracle_action']) != tuple(oracle):
                            raise ValueError('New model did not use this experiment’s saved Oracle')
                    payload = dict(snapshot.identity, key=key, model=name, result=results[name],
                                   source_commit=snapshot.head, checkpoint_sha256=state_sha)
                    if config_sha is not None:
                        payload['configuration_checkpoint_sha256'] = config_sha
                    body = gzip.compress(pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL), mtime=0)
                    model_result(snapshot, key, name, state_sha, body)
                    stage_model_bytes(path, body)
                    additions.append((key, name, state_sha, body))
                    staged_paths[key, name] = path
                    if rebuilt is not None:
                        reconstructed[key] = rebuilt
                if results:
                    try:
                        display_new_model_results(checkpoint, saved_additions, results)
                    except Exception as error:
                        print(f'{cohort}/{key}: result display unavailable — {type(error).__name__}: {error}',
                              file=sys.stderr, flush=True)
            except Exception as error:
                errors += 1
                print(f'{cohort}/{key}: model completion pending — {type(error).__name__}: {error}',
                      file=sys.stderr, flush=True)
            finally:
                if reservation:
                    if any(item[0] == key for item in additions):
                        claimed[key] = reservation
                    else:
                        release_backfill_ref(store, reservation)
        if options.publish and additions:
            try:
                publish_staged()
            except Exception as error:
                print(f'{cohort}: publication pending — {type(error).__name__}: {error}; staging retained',
                      file=sys.stderr, flush=True)
        else:
            print(f'{cohort}: {len(additions)} staged model results; Git unchanged', flush=True)
        total_verified += verified
        total_deferred += results_only
        total_pending += len(keys) * len(names) - verified - results_only * len(names)
        print(f'{cohort}: {verified} verified model results, {results_only} unavailable sources, {errors} errors',
              flush=True)
    expected = (1 if options.experiment else
                len(cohorts) * (1 if allocator_filter else len(plan['allocators'])) *
                len(plan['threats']) * plan['runs'])
    print(f'{PIPELINE}: {total_verified} verified model results of {expected * len(names)} expected; '
          f'{total_deferred} unavailable sources, {total_pending} other pending results', flush=True)
    return not options.publish or total_verified == expected * len(names)


def main():
    from cohort_run_publication import SharedCohortStore
    from daqr.config import tae_workflow
    from daqr.config.experiment_config import ExperimentConfiguration
    from daqr.config.gd_backup_manager import GoogleDriveBackupManager
    from daqr.core import qubit_allocator
    from daqr.evaluation import experiment_runner, model_process_executor
    from daqr.evaluation.multi_run_evaluator import MultiRunEvaluator
    from evaluator_derived_results import read_completed_result
    from p155_causal_history import CausalExperimentConfiguration
    from p155_remote_archive import ExperimentArchive
    from p159_staged_continuation import NotebookLog, optional_log
    from p159_worker_handoff import model_worker_handoff

    class ReverseArchive(ExperimentArchive):
        log_path = None

        def _handoff(self, key, checkpoint, models, evaluator, *, log=None):
            super()._handoff(key, checkpoint, models, evaluator, log=self.log_path)
            if self.log_path is not None:
                self.log_backup_pending = not self.remove_verified_log(key, self.log_path)

    class NoStatus:
        pending = False
        runtime = {}

        def transition(self, _config, _position, state):
            return state == 'running'

    tae_workflow._WORKFLOWS[PIPELINE] = NoStatus()
    experiment_runner.observe_model = model_process_executor.observe_model = lambda *_args: None
    profiles = profiles_from(Path(sys.argv[1]))
    with (Path(tempfile.gettempdir()) / 'pipeline-159-notebook.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        workflow_store, store = tae_workflow.WorkflowStore(), SharedCohortStore()
        _, _, workflow = workflow_store.load(PIPELINE)
        binding, plan = workflow['executionBinding'], workflow['plan']
        if binding['executionId'] != EXECUTION or str(binding['storage']['pipelineId']) != '159' or plan['runs'] != 10:
            raise ValueError('Pipeline 159 is not bound to the approved ten-run execution')
        drive = GoogleDriveBackupManager.pipeline_creation_drive_service()
        drive.drives().get(driveId=binding['storage']['driveId'], fields='id').execute()
        os.environ['DAQR_MODEL_MAX_WORKERS'] = '4'
        scopes = reverse_scopes(plan)
        print(f'Reverse loop: {len(scopes)} scopes in {", ".join(ROWS)}; monitoring off', flush=True)
        for allocator, cohort in scopes:
            replay = 'Tb' if cohort.endswith('Tb') else 'T'
            profile = profiles[f'{allocator}:{replay}:{cohort[1:-len(replay)]}']
            policy = profile['policy']
            for threat in reversed(plan['threats']):
                _, index, workflow = workflow_store.load(PIPELINE)
                if workflow['executionBinding'] != binding or workflow['plan'] != plan:
                    raise ValueError('Pipeline binding or plan changed')
                runtime = index[PIPELINE].get('runnerStatus') or {}
                snapshot = store.open_published(KEY, EXECUTION, cohort)
                key = f'{allocator}/{threat}/10'
                recorded = workflow['allocators'][allocator]['cohorts'][cohort]['threats'][threat]['experiments']
                if key in snapshot.experiments or recorded.get('10', {}).get('state') == 'done':
                    print(f'Skip {allocator}/{cohort}/{threat}/10: already recorded', flush=True)
                    continue
                if not ahead_of_forward(plan, runtime, allocator, cohort):
                    print(f'Reverse boundary reached at {allocator}/{cohort}; no overlapping work started.', flush=True)
                    return
                missing = [position for position in range(1, 10)
                           if f'{allocator}/{threat}/{position}' not in snapshot.experiments]
                if missing:
                    print(f'Skip {key} in {cohort}: missing predecessors {missing}', flush=True)
                    continue
                def restore_position(position):
                    frames = policy['baseFrames'] + (position - 1) * policy['frameStep']
                    return restore(snapshot, allocator, threat, position, frames, plan['models'], read_completed_result)

                with ThreadPoolExecutor(max_workers=4) as workers:
                    saved = dict(zip(range(1, 10), workers.map(restore_position, range(1, 10)), strict=True))
                _, latest, current_workflow = workflow_store.load(PIPELINE)
                if current_workflow['executionBinding'] != binding or current_workflow['plan'] != plan:
                    raise ValueError('Pipeline binding or plan changed during restore')
                if not ahead_of_forward(plan, latest[PIPELINE].get('runnerStatus') or {}, allocator, cohort):
                    print(f'Reverse boundary reached at {allocator}/{cohort}; no overlapping work started.', flush=True)
                    return
                fresh = store.open_published(KEY, EXECUTION, cohort)
                if key in fresh.experiments:
                    continue
                run = store.open_run(KEY, EXECUTION, cohort)
                if run.head != fresh.head or fresh.head != snapshot.head:
                    raise RuntimeError('Checkpoint pin changed during restore; no experiment started for this scope')
                staging = Path(tempfile.mkdtemp(prefix='p159-reverse-'))
                persisted = False
                evaluator = None
                try:
                    original = profile['attacks'][threat]
                    settings = deepcopy(original['configuration'])
                    allocation = settings.pop('allocator')
                    physics = settings.get('physics_params') or {}
                    if 'entanglement_success_factor' in physics:
                        settings['testbed_config'] = dict(settings.get('testbed_config') or {},
                            entanglement_success_factor=physics.pop('entanglement_success_factor'))
                    settings.update(runs=10, resume=False, use_last_backup=False, overwrite=False,
                                    pipeline_storage=binding['storage'], staging_dir=staging, drive_service=drive,
                                    scenarios={threat: settings['scenarios'][threat]})
                    causal = threat in ('adaptive', 'onlineadaptive')
                    factory = CausalExperimentConfiguration if causal else ExperimentConfiguration
                    config = factory(allocator=getattr(qubit_allocator, allocation['class'])(**allocation['kwargs']), **settings)
                    for model, model_settings in original['modelSettings'].items():
                        for field in ('kwargs', 'seed_offset', 'runner_type'):
                            config.algorithm_configs[model][field] = deepcopy(model_settings[field])
                    if causal:
                        config.bind_causal_models()
                    config.resume_allow_drive_downloads = False
                    config.remote_experiment_archive = True
                    evaluator = MultiRunEvaluator(configs=config, base_frames=policy['baseFrames'],
                        frame_step=policy['frameStep'], base_seed=policy['baseSeed'], attack_type=threat)
                    evaluator.env_experiments = {threat: saved}
                    archive = ReverseArchive(config, run, staging, drive_factory=lambda: drive)
                    evaluator._experiment_archive = archive
                    print(f'Start {allocator}/{cohort}/{threat}/10: all nine predecessors verified', flush=True)
                    with optional_log((staging / 'experiment.log').open, 'w', encoding='utf-8') as output:
                        archive.log_path = Path(output.name) if output else None
                        with (redirect_stdout(NotebookLog(sys.stdout, output)),
                              redirect_stderr(NotebookLog(sys.stderr, output)), model_worker_handoff()):
                            evaluator.test_stochastic_environment(attack_type=threat, scenarios=config.test_scenarios,
                                                                  cal_winner=True, parellel=False)
                    current = store.open_published(KEY, EXECUTION, cohort)
                    restore(current, allocator, threat, 10, policy['baseFrames'] + 9 * policy['frameStep'],
                            plan['models'], read_completed_result)
                    persisted = not getattr(archive, 'log_backup_pending', False)
                    print(f'Verified {allocator}/{cohort}/{threat}/10 in Git', flush=True)
                finally:
                    if evaluator is not None:
                        evaluator.cleanup(verbose=False, cooldown_seconds=0)
                    if persisted:
                        shutil.rmtree(staging)
                    else:
                        print(f'Staging retained: {staging}', flush=True)
        print('Reverse pass finished both allocator rows.', flush=True)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--complete-models']:
        from argparse import ArgumentParser, BooleanOptionalAction

        parser = ArgumentParser(description='Add missing models to pinned native Pipeline 159 results')
        parser.add_argument('--models', nargs='+', required=True)
        parser.add_argument('--cohort', action='append')
        parser.add_argument('--experiment')
        parser.add_argument('--output', type=Path, required=True)
        parser.add_argument('--publish', action='store_true')
        parser.add_argument('--parallel-resume', action='store_true')
        parser.add_argument('--existing-work', type=Path)
        parser.add_argument('--restore-legacy-configs', action='store_true',
                            help='Use a verified same-scope P159 configuration for older original runner states')
        parser.add_argument('--legacy-runtime', type=Path,
                            help='Reconstruct historical runners using the pinned original environment')
        parser.add_argument('--runner-replay-index', '--recorded-allocations', type=Path,
                            help='Exact Random replay recipes bound to pinned runner results')
        parser.add_argument('--allocator', choices=('Default', 'Random', 'Dynamic', 'ThompsonSampling'))
        parser.add_argument('--retry-zero-reward', action=BooleanOptionalAction, default=False,
                            help='Retry rewards shown as 0.00 until positive; disable for the native three-attempt limit')
        options = parser.parse_args(sys.argv[2:])
        if options.parallel_resume and (not options.publish or len(set(options.models)) != 1):
            parser.error('--parallel-resume requires --publish and one target model')
        if options.experiment and len(options.cohort or []) != 1:
            parser.error('--experiment needs exactly one --cohort')
        if options.experiment and options.allocator and not options.experiment.startswith(options.allocator + '/'):
            parser.error('--experiment must belong to --allocator')
        sys.exit(0 if complete_models(options) else 2)
    else:
        main()
