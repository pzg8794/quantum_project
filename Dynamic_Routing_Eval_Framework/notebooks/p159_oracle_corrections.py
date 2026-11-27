"""Audit and version Oracle-derived fields of verified P159 backfill records."""

from argparse import ArgumentParser
import base64
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import gzip
import hashlib
import io
import json
from operator import index
from pathlib import Path
import pickle
from urllib.error import HTTPError

import numpy as np

from cohort_run_publication import SharedCohortStore
from evaluator_derived_results import ResultUnpickler
from p159_reverse_launcher import EXECUTION, KEY, model_result


MODEL = 'iCEpochGreedyNeuralUCB'
PINS = {
    'S1T': ('bc0649c5048aa534460b0675369e6175821c41e5', 39),
    'S1Tb': ('e0221f19fd66ed38fb8026fdac35723392beded6', 36),
    'S1.5T': ('d82b70db8418c517df1f7d8cd1fc200759c4ddb8', 59),
    'S1.5Tb': ('47e072d57ee315ec3f8e382a5140e77425225f73', 45),
    'S2T': ('94470f83eb33f0df43ebdb932034ab76133531d2', 45),
    'S2Tb': ('1afad4991cdb6a1a315064bcd5fbb0531d7619aa', 45),
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load_payload(data):
    with gzip.open(io.BytesIO(data), 'rb') as stream:
        payload = ResultUnpickler(stream).load()
        if stream.read(1):
            raise ValueError('Unexpected trailing model data')
    return payload


def correct_result(result, checkpoint, key):
    allocator, threat, position = key.split('/')
    frames = result['frames_count']
    baseline = checkpoint['results']['Oracle']
    if (checkpoint['id'] != int(position) or checkpoint['allocator_id'] != allocator
            or result['attack_type'] != threat or baseline['attack_type'] != threat
            or frames != checkpoint['frames_count'] or frames != baseline['frames_count']
            or baseline.get('error') or not checkpoint['is_complete'] or frames < 1):
        raise ValueError('The saved Oracle does not belong to this experiment')
    saved = result['model_results']
    known = {'regret_list', 'final_regret', 'oracle_path', 'oracle_action'}
    reference_fields = ('oracle', 'regret', 'efficiency', 'gap')
    if ({field for field in saved if any(word in field.lower() for word in reference_fields)} - known
            or any(word in field.lower() for field in result for word in reference_fields)):
        raise ValueError('Unexpected Oracle-derived field requires review')
    original = baseline['model_results']
    decisions = original['path_action_list']
    if len(decisions) != frames or len(original['reward_list']) != frames:
        raise ValueError('Incomplete original Oracle decision or reward history')
    before = (index(saved['oracle_path']), index(saved['oracle_action']))
    after = tuple(map(index, decisions[0]))
    env = checkpoint['environment'].get_environment_info()
    mask, rewards = env['attack_pattern'], env['reward_functions']
    history = np.asarray(saved['reward_list'], dtype=float)
    if (not isinstance(mask, np.ndarray) or mask.ndim != 2 or mask.shape[0] != frames
            or history.shape != (frames,) or not np.isfinite(history).all()
            or not np.isclose(history[-1], result['final_reward'], rtol=1e-10, atol=1e-10)):
        raise ValueError('The original static replay inputs are not complete')
    observed = np.diff(history, prepend=0.0)

    def regret(decision):
        route, action = decision
        if not (0 <= route < min(len(rewards), mask.shape[1]) and 0 <= action < len(rewards[route])):
            raise ValueError('Oracle decision lies outside this experiment')
        values = np.cumsum(np.maximum(0, float(rewards[route][action]) * mask[:, route] - observed))
        if not np.isfinite(values).all():
            raise ValueError('Invalid computed regret')
        return values

    reproduced = regret(before)
    if (not np.allclose(saved['regret_list'], reproduced, rtol=1e-8, atol=1e-8)
            or not np.isclose(saved['final_regret'], reproduced[-1], rtol=1e-8, atol=1e-8)):
        raise ValueError('Saved regret was not reproduced from the pinned inputs')
    corrected = regret(after)
    updated = {**result, 'model_results': {**saved, 'oracle_path': after[0], 'oracle_action': after[1],
               'regret_list': corrected.tolist(), 'final_regret': float(corrected[-1])}}
    return updated, dict(previousDecision=list(before), originalDecision=list(after),
                         previousRegret=float(saved['final_regret']), correctedRegret=float(corrected[-1]))


def original_scope(store, staging):
    for cohort, (commit, expected) in PINS.items():
        identity = dict(pipeline=KEY, execution=EXECUTION, cohort=cohort)
        tag = f'versions/{KEY}/{EXECUTION}/{cohort}/{commit}'
        if store.ref('tags/' + tag) != commit:
            raise ValueError(f'{cohort}: invalid original pin')
        snapshot = store._read_index('run.json', commit)
        if any(snapshot[field] != value for field, value in identity.items()):
            raise ValueError(f'{cohort}: unexpected snapshot identity')
        matched = []
        for key, row in snapshot['experiments'].items():
            reference = row.get('modelResults', {}).get(MODEL)
            if not reference:
                continue
            state_sha = row['state']['sha256']
            path = staging / f"{cohort}-{key.replace('/', '-')}-{state_sha[:16]}.pkl.gz"
            if not path.is_file():
                continue
            data = path.read_bytes()
            if len(data) != reference['size'] or digest(data) != reference['sha256']:
                raise ValueError(f'{cohort}/{key}: staged original differs from Git')
            payload = load_payload(data)
            if payload.get('configuration_checkpoint_sha256'):
                expected_fields = {**identity, 'key': key, 'model': MODEL, 'checkpoint_sha256': state_sha}
                if any(payload.get(field) != value for field, value in expected_fields.items()):
                    raise ValueError(f'{cohort}/{key}: original model identity differs')
                matched.append((cohort, commit, key, row['state'], reference, path))
        if len(matched) != expected:
            raise ValueError(f'{cohort}: matched {len(matched)} legacy results; expected {expected}')
        yield from matched


def audit_one(store, output, scope):
    cohort, commit, key, state, reference, path = scope
    data = path.read_bytes()
    if digest(data) != reference['sha256']:
        raise ValueError('Original model bytes changed')
    payload = load_payload(data)
    state_bytes = store.read(commit, state['path'], state['size'], state['sha256'])
    checkpoint = pickle.loads(state_bytes)
    result, proof = correct_result(payload['result'], checkpoint, key)
    changed = proof['previousDecision'] != proof['originalDecision']
    entry = dict(cohort=cohort, commit=commit, key=key, stateSha256=state['sha256'],
                 original=reference, status='corrected' if changed else 'verified-unchanged', **proof)
    if changed:
        payload['result'] = result
        payload['oracle_correction'] = dict(version=1, previous_sha256=reference['sha256'], **proof)
        corrected = gzip.compress(pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL), mtime=0)
        name = f"{cohort}-{key.replace('/', '-')}-{digest(corrected)[:16]}.pkl.gz"
        (output / name).write_bytes(corrected)
        entry.update(file=name, correctedSha256=digest(corrected))
    return entry


def audit(store, staging, output):
    output.mkdir(mode=0o700, exist_ok=True)
    scopes = list(original_scope(store, staging))
    print(f'{len(scopes)} Git-verified legacy results in scope', flush=True)

    def check(scope):
        try:
            return audit_one(store, output, scope)
        except Exception as error:
            cohort, _commit, key, *_ = scope
            return dict(cohort=cohort, key=key, status='blocked', reason=f'{type(error).__name__}: {error}')

    with ThreadPoolExecutor(max_workers=3) as workers:
        entries = []
        for entry in workers.map(check, scopes):
            entries.append(entry)
            if len(entries) % 10 == 0 or entry['status'] == 'blocked':
                print(len(entries), entry['cohort'], entry['key'], entry['status'], entry.get('reason', ''), flush=True)
    report = dict(pipeline=KEY, execution=EXECUTION, model=MODEL, entries=entries)
    receipt = output / 'audit.json'
    temporary = output / '.audit-next'
    temporary.write_text(json.dumps(report, indent=2) + '\n')
    temporary.replace(receipt)
    for status in ('corrected', 'verified-unchanged', 'blocked'):
        print(status, sum(entry['status'] == status for entry in entries), flush=True)
    return not any(entry['status'] == 'blocked' for entry in entries)


def publish(store, output):
    report = json.loads((output / 'audit.json').read_text())
    if ((report['pipeline'], report['execution'], report['model']) != (KEY, EXECUTION, MODEL)
            or len(report['entries']) != sum(count for _, count in PINS.values())
            or any(item['status'] not in ('corrected', 'verified-unchanged') for item in report['entries'])):
        raise ValueError('A complete verified audit is required before publication')
    with (output.parent / 'backfill.lock').open('ab') as lock:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for cohort in PINS:
            snapshot = store.open_published(KEY, EXECUTION, cohort)
            run = store.open_run(KEY, EXECUTION, cohort)
            if run.head != snapshot.head or run.prior != snapshot.prior:
                raise ValueError(f'{cohort}: unpublished or concurrently updated work')
            files, changed = {}, {}
            experiments = deepcopy(run.experiments)
            for entry in report['entries']:
                if entry['cohort'] != cohort:
                    continue
                key = entry['key']
                row = experiments[key]
                previous = row['modelResults'][MODEL]
                if row['state']['sha256'] != entry['stateSha256']:
                    raise ValueError(f'{cohort}/{key}: native checkpoint changed')
                if entry['status'] == 'verified-unchanged':
                    if previous != entry['original']:
                        raise ValueError(f'{cohort}/{key}: unchanged result superseded')
                    continue
                if previous['sha256'] == entry['correctedSha256']:
                    run.read_model_addition(key, MODEL)
                    continue
                if previous != entry['original']:
                    raise ValueError(f'{cohort}/{key}: model result changed')
                data = (output / entry['file']).read_bytes()
                if digest(data) != entry['correctedSha256']:
                    raise ValueError(f'{cohort}/{key}: correction failed integrity check')
                model_result(snapshot, key, MODEL, entry['stateSha256'], data)
                path = f'experiments/{key}/model-results/revisions/oracle-v1/{MODEL}.pkl.gz'
                files[path] = data
                reference = dict(path=path, size=len(data), sha256=digest(data),
                                 stateSha256=entry['stateSha256'])
                row['modelResults'][MODEL] = reference
                changed[key] = reference
            if not files:
                continue
            files['run.json'] = store.encode(dict(run.identity, experiments=experiments))
            commit, _ = store._commit(run.head, store.tree(run.head), files, 'Version P159 same-experiment Oracle corrections')
            for reference in changed.values():
                store.read(commit, reference['path'], reference['size'], reference['sha256'])
            store.advance('heads/' + run.branch, commit)
            run.head, run.experiments = commit, experiments
            run.publish()
            pinned = store.open_published(KEY, EXECUTION, cohort)
            if pinned.head != commit:
                raise ValueError(f'{cohort}: corrected pin failed readback')
            for key, reference in changed.items():
                if digest(pinned.read_model_addition(key, MODEL)) != reference['sha256']:
                    raise ValueError(f'{cohort}/{key}: published correction differs')
            print(cohort, len(changed), commit, flush=True)


def publish_receipt(store, output):
    receipt_path = output / 'audit.json'
    raw = receipt_path.read_bytes()
    report = json.loads(raw)
    if ((report['pipeline'], report['execution'], report['model']) != (KEY, EXECUTION, MODEL)
            or len(report['entries']) != sum(count for _, count in PINS.values())):
        raise ValueError('Audit receipt has the wrong scope')
    pins = {}
    for cohort in PINS:
        snapshot = store.open_published(KEY, EXECUTION, cohort)
        pins[cohort] = snapshot.head
        for entry in (item for item in report['entries'] if item['cohort'] == cohort):
            if entry['status'] not in ('corrected', 'verified-unchanged'):
                raise ValueError('Unverified audit result')
            row = snapshot.experiments[entry['key']]
            expected = entry.get('correctedSha256', entry['original']['sha256'])
            if (row['state']['sha256'] != entry['stateSha256']
                    or row['modelResults'][MODEL]['sha256'] != expected):
                raise ValueError(f"{cohort}/{entry['key']}: audit is not published")
    document = json.dumps({**report, 'correctedCohortPins': pins}, indent=2).encode() + b'\n'
    path = f'audits/{KEY}/experiment-oracle-v1.json'
    endpoint = '/contents/' + path
    try:
        prior = store._api(endpoint)
    except HTTPError as error:
        if error.code != 404:
            raise
        result = store._api(endpoint, method='PUT', payload=dict(
            message='Record verified P159 experiment Oracle audit',
            content=base64.b64encode(document).decode(), branch='main'))
        commit = result['commit']['sha']
    else:
        if base64.b64decode(prior['content']) != document:
            raise ValueError('An immutable Oracle audit receipt already exists')
        commit = store.ref('heads/main')
    if store.read(commit, path, len(document), digest(document)) != document:
        raise ValueError('Published audit receipt did not match')
    print(f'Audit receipt verified: {commit}/{path}', flush=True)
    for entry in report['entries']:
        if entry['status'] == 'corrected':
            candidate = output / entry['file']
            if candidate.is_file() and digest(candidate.read_bytes()) == entry['correctedSha256']:
                candidate.unlink()
    receipt_path.unlink()


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('audit', 'publish', 'receipt'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--staging', type=Path, default=Path('verified-results'))
    options = parser.parse_args()
    store = SharedCohortStore()
    if options.action == 'audit':
        raise SystemExit(0 if audit(store, options.staging, options.output) else 2)
    if options.action == 'publish':
        publish(store, options.output)
    else:
        publish_receipt(store, options.output)
