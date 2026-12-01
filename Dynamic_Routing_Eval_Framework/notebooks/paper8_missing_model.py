"""Complete only missing EpochGreedy results on pinned, completed paper runs."""

import argparse
from copy import copy, deepcopy
import gzip
import hashlib
from http.client import IncompleteRead
from pathlib import Path
import pickle
import re
from tempfile import TemporaryDirectory
from time import sleep, time
from urllib.error import HTTPError

from cohort_run_publication import RunCohort, SharedCohortStore
from daqr.config.experiment_config import ExperimentConfiguration
from daqr.config.local_backup_manager import LocalBackupManager
from daqr.config.pipeline_backup_index import GitHubRateLimited, github_rate_limit
from daqr.config.tae_workflow import WorkflowStore
from daqr.evaluation.experiment_runner import QuantumExperimentRunner
from p155_github_checkpoint_store import retryable_github_error
from p159_reverse_launcher import (
    bind_saved_oracle, display_new_model_results, model_result, publish_model_batch,
    replay_saved_rewards, stage_model_bytes,
)
from route_mediation_replay import MODEL


PIPELINE = 'pipeline-130'
EXECUTION = 'p130-paper-1000-1000-1-paper8_m1_rate_only-t'


def complete_verified_model(checkpoint, storage, expected_frames):
    import numpy as np
    import torch

    if checkpoint['frames_count'] != expected_frames or not checkpoint['is_complete']:
        raise ValueError('Saved runner is not the registered completed experiment')
    torch.set_num_threads(1)
    checked = dict(checkpoint, environment=deepcopy(checkpoint['environment']))
    config = copy(checkpoint['configs'])
    env_info = checked['environment'].get_environment_info()
    registered = ExperimentConfiguration.default_algorithm_configs(config.seed_offset)
    mask, rewards = env_info['attack_pattern'], env_info['reward_functions']
    if isinstance(mask, np.ndarray):
        replay_saved_rewards(checkpoint['results'], rewards, mask)
    else:
        from p155_causal_history import CausalExperimentConfiguration, ScenarioMask

        if not isinstance(mask, ScenarioMask):
            raise ValueError('The original causal environment adapter is unavailable')
        for name in ('Oracle', 'GNeuralUCB'):
            saved = checkpoint['results'][name]['model_results']
            decisions = saved['path_action_list']
            session = mask.open_session()
            for frame, (path, _) in enumerate(decisions):
                session.begin(frame)
                session.observe(frame, path)
            replay_saved_rewards({name: checkpoint['results'][name]}, rewards, session.policy_mask)
        CausalExperimentConfiguration.causal_algorithm_configs(registered)
    bind_saved_oracle(checked, config)
    config.routing_fairness_mediator = None
    candidate = dict(checkpoint, configs=config)
    with TemporaryDirectory(prefix='paper8-model-backfill-') as directory:
        staging = Path(directory)
        manager = LocalBackupManager(config.day_str, staging, pipeline_storage=storage, staging_dir=staging)
        manager.drive = None
        manager.remote_available = manager.registry_autosave = False
        manager.mode = 'local'
        additions = QuantumExperimentRunner.complete_saved_models(candidate, {MODEL: registered[MODEL]}, manager)
    result = additions[MODEL]
    observed = result['model_results']
    expected = tuple(checkpoint['results']['Oracle']['model_results']['path_action_list'][0])
    if (observed['oracle_path'], observed['oracle_action']) != expected:
        raise ValueError('New result does not reference the same experiment’s Oracle')
    return result


def publish_saved_batch(store, snapshot, additions, *, reconstructed=None, defer_unavailable=False):
    delay, conflicts, refresh = 2, 0, False
    while True:
        try:
            if refresh:
                snapshot = store.open_published(**snapshot.identity)
            pending = []
            for key, name, digest, body in additions:
                if name not in snapshot.experiments[key].get('modelResults', {}):
                    pending.append((key, name, digest, body))
                elif snapshot.read_model_addition(key, name) != body:
                    raise ValueError(f'{key}/{name}: pinned model result differs from staging')
            if reconstructed:
                missing = {key: body for key, body in reconstructed.items() if not snapshot.experiments[key].get('state')}
                return publish_model_batch(store, snapshot, pending, reconstructed=missing) if pending or missing else snapshot
            return publish_model_batch(store, snapshot, pending) if pending else snapshot
        except (OSError, IncompleteRead) as error:
            if defer_unavailable or not retryable_github_error(error):
                raise
            if isinstance(error, HTTPError):
                error.close()
            print(f'{snapshot.identity["cohort"]}: Git unavailable; retrying in {delay}s with staging intact.',
                  flush=True)
            refresh = True
            sleep(delay)
            delay = min(delay * 2, 60)
        except ValueError as error:
            if conflicts == 3 or str(error) not in ('Publish only a current, nonempty run branch',
                                                    'Cohort pin changed during model completion'):
                raise
            sleep(2 ** conflicts)
            conflicts += 1
            refresh = True


def publish_native_staging(identity, entries, recovery):
    store = SharedCohortStore(wait_for_quota=False, quota_metadata_fallback=True)
    snapshot = store.open_published(**identity)
    staging = entries[0][3].parent
    queued = {entry[0]: entry for entry in entries}
    admitted_keys = set(queued)
    for key, record in snapshot.experiments.items():
        prefix = identity['cohort'] + '-' + key.replace('/', '-') + '-'
        paths = list(staging.glob(prefix + '*.pkl.gz'))
        if not paths:
            continue
        if len(paths) != 1:
            raise ValueError('Ambiguous native staged experiment')
        path = paths[0]
        digest = path.name[len(prefix):-len('.pkl.gz')]
        if not re.fullmatch(r'[a-f0-9]{64}', digest):
            raise ValueError('Invalid native staged runner reference')
        source_path = None
        state = record.get('state')
        if state:
            if state['sha256'] != digest:
                raise ValueError('Native staged runner differs from the saved experiment')
        elif recovery and recovery.state_path(snapshot, key).is_file():
            source = recovery.recover(snapshot, key)
            if hashlib.sha256(source).hexdigest() != digest:
                raise ValueError('Recovered native input differs from staged model reference')
            source_path = recovery.state_path(snapshot, key)
        else:
            raise ValueError('Native staged result lacks its verified original input')
        discovered = (key, MODEL, digest, path, hashlib.sha256(path.read_bytes()).hexdigest(), source_path)
        if key in queued and queued[key][4] != discovered[4]:
            raise ValueError('Queued native result changed before publication')
        queued[key] = discovered
    additions, reconstructed = [], {}
    retained = []
    for key, name, digest, path, body_sha, source_path in queued.values():
        if not path.is_file():
            saved = snapshot.read_model_addition(key, name)
            if saved is None or hashlib.sha256(saved).hexdigest() != body_sha:
                raise ValueError('Missing native staging has no identical verified Git result')
            model_result(snapshot, key, name, digest, saved)
            continue
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != body_sha:
            raise ValueError('Native staged result changed during publication')
        model_result(snapshot, key, name, digest, body)
        additions.append((key, name, digest, body))
        if source_path is not None:
            source = source_path.read_bytes()
            if hashlib.sha256(source).hexdigest() != digest:
                raise ValueError('Native staged runner changed during publication')
            reconstructed[key] = source
        retained.append((key, name, digest, path, body_sha, source_path))
    if not retained:
        return
    published = publish_saved_batch(store, snapshot, additions,
        reconstructed=reconstructed or None, defer_unavailable=True)
    for key, name, digest, path, body_sha, source_path in retained:
        if hashlib.sha256(path.read_bytes()).hexdigest() != body_sha:
            raise ValueError('Verified native staging changed before cleanup')
    for key, name, digest, path, body_sha, source_path in retained:
        if key not in admitted_keys:
            continue
        path.unlink()
        if recovery:
            try:
                recovery.cleanup_verified(published, key, name)
            except Exception as error:
                print(f'{identity["cohort"]}/{key}: verified input cleanup pending: {type(error).__name__}', flush=True)
    print(f'{identity["cohort"]}: background publication verified {len(retained)} model results in Git.', flush=True)


def complete(args):
    if not getattr(args, 'background_publication', False):
        return _complete(args)
    from daqr.config.publication_retry import PublicationRetryScheduler

    publisher = PublicationRetryScheduler()
    jobs = []
    try:
        completed, skipped, pending = _complete(args, publisher=publisher, publication_jobs=jobs)
        print('Native computation finished; draining background publication only. Staging retained until verified.', flush=True)
        publisher.drain()
        failed = sum((publisher.status('git', key) or {}).get('state') != 'succeeded' for key in jobs)
        return completed, skipped, pending + failed
    finally:
        publisher.close(drain=False)


def _complete(args, *, publisher=None, publication_jobs=None):
    pipeline_id = getattr(args, 'pipeline', 130)
    name, pipeline = f'Pipeline_{pipeline_id}', f'pipeline-{pipeline_id}'
    model_inputs = getattr(args, 'model_inputs', None)
    workflows = WorkflowStore()
    workflows.quota_metadata_fallback = bool(model_inputs)
    _, index, workflow = workflows.load(name)
    binding, plan = workflow['executionBinding'], workflow['plan']
    execution = binding['executionId']
    if pipeline_id == 130 and (execution != EXECUTION or plan['runs'] != 1):
        raise ValueError('P130 is not bound to its verified Paper 8 one-run execution')
    if not execution.startswith(f'p{pipeline_id}-paper-'):
        raise ValueError('The selected execution is not the registered paper run')
    status = index[name]
    if ((status.get('runnerStatus') or {}).get('state') == 'running'
            or status.get('table', {}).get('status') != 'done'):
        raise ValueError(f'P{pipeline_id} is not a verified idle, completed execution')
    schedule = workflow['settings']
    store_options = dict(wait_for_quota=True)
    if model_inputs:
        store_options['quota_metadata_fallback'] = True
    store = SharedCohortStore(**store_options)
    args.staging.mkdir(parents=True, exist_ok=True)
    recovery = None
    if model_inputs:
        from paper_saved_model_inputs import SavedModelInputRecovery
        recovery = SavedModelInputRecovery(workflow, model_inputs, args.staging / 'original-inputs')
    verified = skipped = pending = 0
    for cohort in args.cohort or plan['cohorts']:
        snapshot = store.open_published(pipeline, execution, cohort)
        expected = {f'{allocator}/{threat}/{position}'
                    for allocator in plan['allocators'] for threat in plan['threats']
                    for position in range(1, plan['runs']+1)}
        if set(snapshot.experiments) != expected:
            raise ValueError(f'P{pipeline_id}/{cohort}: saved positions differ from its registered plan')
        buffered, reconstructed = [], {}

        def source_state(key, record, *, create=False):
            if record.get('state'):
                return record['state'], None
            if recovery and (create or recovery.state_path(snapshot, key).is_file()):
                body = recovery.recover(snapshot, key)
                return RunCohort.reconstructed_state(key, record['recoveredState'], body), body
            return None, None

        def staged_path(key, record):
            digest = (record.get('state') or {}).get('sha256')
            return args.staging / f"{cohort}-{key.replace('/', '-')}-{digest}.pkl.gz"

        def publish(snapshot):
            if not buffered:
                return snapshot
            if publisher is not None:
                from daqr.config.publication_retry import retryable_publication_error

                entries = tuple((key, name, digest, path, hashlib.sha256(body).hexdigest(),
                    recovery.state_path(snapshot, key) if key in reconstructed else None)
                    for (key, name, digest, body), path in buffered)
                identity = dict(snapshot.identity)
                job_key = '/'.join(identity[field] for field in ('pipeline', 'execution', 'cohort')) + ':' + hashlib.sha256(
                    repr([(entry[0], entry[4]) for entry in entries]).encode()).hexdigest()
                admitted = publisher.submit('git', job_key,
                    lambda: publish_native_staging(identity, entries, recovery), retryable_publication_error)
                publication_jobs.append(job_key)
                print(f'{cohort}: {len(entries)} saved model results '
                      + ('queued for background publication.' if admitted else 'retained locally; publication queue pending.'), flush=True)
                buffered.clear()
                reconstructed.clear()
                return snapshot
            retry_at = getattr(args, 'publication_retry_at', None)
            if getattr(args, 'defer_publication', False) and (retry_at is None or time() < retry_at):
                print(f'{cohort}: {len(buffered)} completed additions retained locally; publication deferred.', flush=True)
                buffered.clear()
                reconstructed.clear()
                return snapshot
            additions = [item for item, _ in buffered]
            wait_for_quota = store.wait_for_quota if recovery else None
            if recovery:
                store.wait_for_quota = False
            try:
                options = dict(defer_unavailable=True) if recovery else {}
                if reconstructed:
                    options['reconstructed'] = reconstructed
                published = publish_saved_batch(store, snapshot, additions, **options)
            except (GitHubRateLimited, OSError, IncompleteRead) as error:
                limit = github_rate_limit(error.code, error.headers) if isinstance(error, HTTPError) else (
                    error if isinstance(error, GitHubRateLimited) else None)
                unavailable = (limit is not None or retryable_github_error(error)
                               or isinstance(error, HTTPError) and error.code in (401, 403))
                if not recovery or not unavailable:
                    raise
                if isinstance(error, HTTPError):
                    error.close()
                args.defer_publication = True
                args.publication_retry_at = time() + (limit.delay if limit is not None else 60)
                print(f'{cohort}: Git publication pending; continuing computation with native staging intact.', flush=True)
                buffered.clear()
                reconstructed.clear()
                return snapshot
            finally:
                if recovery:
                    store.wait_for_quota = wait_for_quota
            for item, path in buffered:
                path.unlink()
                if recovery:
                    recovery.cleanup_verified(published, item[0], MODEL)
            buffered.clear()
            reconstructed.clear()
            return published

        for key, record in snapshot.experiments.items():
            if args.allocator and key.split('/')[0] != args.allocator:
                continue
            state, rebuilt = source_state(key, record)
            if not state:
                continue
            staged = staged_path(key, dict(state=state))
            if not staged.is_file():
                continue
            digest, body = state['sha256'], staged.read_bytes()
            model_result(snapshot, key, MODEL, digest, body)
            buffered.append(((key, MODEL, digest, body), staged))
            if rebuilt is not None:
                reconstructed[key] = rebuilt
        recovered = {item[0] for item, _ in buffered
                     if MODEL not in snapshot.experiments[item[0]].get('modelResults', {})}
        if buffered:
            snapshot = publish(snapshot)
            verified += len(recovered)
            destination = 'Git' if all(MODEL in snapshot.experiments[key].get('modelResults', {})
                                      for key in recovered) else 'local staged'
            print(f'{cohort}: verified {len(recovered)} new {destination} model results.', flush=True)
        if args.limit is not None and verified >= args.limit:
            return verified, skipped, pending

        for key, record in snapshot.experiments.items():
            if key in recovered:
                continue
            if args.allocator and key.split('/')[0] != args.allocator:
                continue
            if MODEL in record.get('modelResults', {}):
                state, addition = record.get('state'), record['modelResults'][MODEL]
                if (not state or addition.get('stateSha256') != state['sha256']
                        or not re.fullmatch(r'[a-f0-9]{64}', addition.get('sha256', ''))
                        or not isinstance(addition.get('size'), int) or addition['size'] <= 0):
                    raise ValueError('Saved model addition is not bound to its native experiment')
                skipped += 1
                continue
            try:
                state, rebuilt = source_state(key, record, create=True)
                if not state:
                    pending += 1
                    print(f'{cohort}/{key}: waiting for the exact original runner state', flush=True)
                    continue
                digest = state['sha256']
                staged = staged_path(key, dict(state=state))
                checkpoint = pickle.loads(rebuilt if rebuilt is not None else snapshot.read(key, 'state'))
                allocator, threat, position = key.split('/')
                frames = schedule['base_frames'] + (int(position)-1)*schedule['frame_step']
                if (checkpoint['id'] != int(position) or checkpoint['allocator_id'] != allocator
                        or checkpoint['frames_count'] != frames
                        or any(row.get('attack_type') != threat for row in checkpoint['results'].values())):
                    raise ValueError('Saved runner identity does not match the pinned case')
                if MODEL in checkpoint['results']:
                    skipped += 1
                    continue
                print(f'P{pipeline_id}/{cohort}/{key}: running only {MODEL}', flush=True)
                result = complete_verified_model(checkpoint, binding['storage'], frames)
                payload = {**snapshot.identity, 'key': key, 'model': MODEL,
                           'checkpoint_sha256': digest, 'result': result}
                body = gzip.compress(pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL), mtime=0)
                model_result(snapshot, key, MODEL, digest, body)
                stage_model_bytes(staged, body)
                try:
                    display_new_model_results(checkpoint, {}, {MODEL: result})
                except Exception as error:
                    print(f'{cohort}/{key}: result display pending: {error}', flush=True)
            except (ValueError, KeyError, LookupError) as error:
                pending += 1
                print(f'{cohort}/{key}: source or result not verified: {error}', flush=True)
                continue
            buffered.append(((key, MODEL, digest, body), staged))
            if rebuilt is not None:
                reconstructed[key] = rebuilt
            verified += 1
            if len(buffered) == 5 or verified == args.limit:
                snapshot = publish(snapshot)
                destination = 'Git' if MODEL in snapshot.experiments[key].get('modelResults', {}) else 'local staged'
                print(f'{cohort}: verified new {destination} model results so far: {verified}', flush=True)
            if verified == args.limit:
                return verified, skipped, pending
        publish(snapshot)
    retry_at = getattr(args, 'publication_retry_at', None)
    if publisher is None and getattr(args, 'defer_publication', False) and retry_at is not None:
        delay = max(0, retry_at - time())
        if delay:
            print(f'Native computation finished; {delay:.0f}s until publication retry. Staging retained.', flush=True)
            sleep(delay)
        args.defer_publication = False
        return complete(args)
    return verified, skipped, pending


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pipeline', type=int, choices=(100, 110, 120, 130, 164, 165, 166, 167), default=130)
    parser.add_argument('--staging', required=True, type=Path)
    parser.add_argument('--cohort', action='append')
    parser.add_argument('--allocator')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--model-inputs', type=Path)
    parser.add_argument('--defer-publication', action='store_true')
    parser.add_argument('--publication-retry-at', type=float)
    parser.add_argument('--background-publication', action='store_true',
                        help='Publish native staged batches on an independent retry worker')
    args = parser.parse_args()
    completed, skipped, pending = complete(args)
    if args.background_publication:
        print(f'P{args.pipeline}: {completed} completed results handled, {skipped} already saved, '
              f'{pending} input/publication items pending. Unpublished native staging is retained.')
    else:
        destination = 'staged locally' if args.defer_publication else 'published'
        print(f'P{args.pipeline}: {completed} {destination}, {skipped} already saved, {pending} waiting for verified input.')
    return 0 if not pending else 1


if __name__ == '__main__':
    raise SystemExit(main())
