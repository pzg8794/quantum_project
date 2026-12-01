import base64
from copy import deepcopy
import hashlib
import json
import re
import time
from urllib.error import HTTPError

from cohort_versions import CohortVersions
from p155_github_checkpoint_store import CohortCheckpointSearch, GitHubCheckpointStore


def seed_registered_workflow(document, display_name, version, snapshots):
    from daqr.pipeline.creation import PipelineSettings, initial_workflow

    plan, settings, binding = (version[key] for key in ('plan', 'settings', 'executionBinding'))
    same_execution = (document.get('executionBinding') or {}).get('executionId') == binding['executionId']
    scales = tuple(dict.fromkeys(float(cohort[1:-2] if cohort.endswith('Tb') else cohort[1:-1])
                                for cohort in plan['cohorts']))
    seed = initial_workflow(int(binding['storage']['pipelineId']), PipelineSettings(
        name=display_name, runs=plan['runs'], base_frames=settings['base_frames'],
        frame_step=settings['frame_step'], attack_intensity=settings['attack_intensity'],
        physics_model=settings['physics_model'], allocators=plan['allocators'], threats=plan['threats'],
        models=plan['models'], scales=scales))
    if not set(plan['cohorts']) <= set(seed['plan']['cohorts']):
        raise ValueError('Registered cohort is outside the initialized scope')
    observed = document.get('allocators', {}) if same_execution else {}
    for allocator, allocation in seed['allocators'].items():
        saved = observed.get(allocator, {}).get('cohorts', {})
        allocation['cohorts'] = {cohort: allocation['cohorts'][cohort] for cohort in plan['cohorts']}
        for cohort, node in allocation['cohorts'].items():
            previous = saved.get(cohort, {}).get('threats', {})
            records = snapshots.get(cohort, {})
            for threat, attack in node['threats'].items():
                for position, experiment in attack['experiments'].items():
                    prior = previous.get(threat, {}).get('experiments', {}).get(position, {})
                    if prior:
                        experiment['state'] = prior['state']
                        for model in plan['models']:
                            experiment['models'][model].update(prior.get('models', {}).get(model, {}))
                    saved_run = records.get(f'{allocator}/{threat}/{position}', {})
                    if (experiment['state'] != 'running' and (saved_run.get('state')
                            or (saved_run.get('recoveredState') or {}).get('kind') == 'completed-results-only')):
                        experiment['state'] = 'done'
                        for model in experiment['models'].values():
                            model['state'] = 'done'
    stages = seed['stageStatus']
    stages['cohorts']['expected'] = len(plan['allocators']) * len(plan['cohorts'])
    stages['experiments']['expected'] = stages['cohorts']['expected'] * len(plan['threats'])
    stages['models']['expected'] = stages['experiments']['expected'] * len(plan['models'])
    stages['evaluators'] = {name: deepcopy(stages[name]) for name in ('allocators', 'experiments', 'models')}
    for name in ('experiments', 'models'):
        stages[name].pop('expected')
    result = deepcopy(document)
    if not same_execution:
        for key in ('runtime', 'state', 'status', 'readiness', 'collected'):
            result.pop(key, None)
    result.setdefault('readiness', seed['readiness'])
    result.update(displayName=display_name, executionBinding=deepcopy(binding),
                  plan=deepcopy(plan), settings=deepcopy(settings), allocators=seed['allocators'],
                  stageStatus=stages)
    return result


def publish_registered_workflow(tracker, display_name, version, snapshots, *, preserve_heartbeat=False,
                                source=None, initial_snapshot=None):
    from tae_background_status import reconcile_cohort_report

    if getattr(tracker, 'local_only', False) is True:
        tracker.document = seed_registered_workflow(
            tracker.document if source is None else source, display_name, version, snapshots)
        return tracker.write_live_status()

    for attempt in range(4):
        head, index, previous = (initial_snapshot if attempt == 0 and initial_snapshot is not None
                                 else tracker.store.load(tracker.pipeline))
        entry = index[tracker.pipeline]
        heartbeat = entry.get('runnerStatus') or {}
        running = heartbeat.get('state') == 'running'
        if running and time.time() - heartbeat.get('updated', 0) < heartbeat.get('heartbeatTimeout', 180):
            raise RuntimeError('Workflow activation deferred while a runner owns this pipeline')
        initialized = seed_registered_workflow(previous, display_name, version, snapshots)
        tracker.head, tracker.index, tracker.document = head, index, initialized
        if (initial_snapshot is not None and not running and previous.get('plan') == initialized['plan']
                and previous.get('executionBinding') == initialized['executionBinding']):
            return
        if initialized == previous and not running:
            return
        projected = dict(entry, allocators=reconcile_cohort_report(initialized, {}, snapshots))
        if not preserve_heartbeat:
            projected.pop('runnerStatus', None)
        tracker.pending = True
        try:
            tracker.head, tracker.index = tracker.store.publish(
                head, dict(index, **{tracker.pipeline: projected}), initialized, tracker.files())
        except RuntimeError:
            if attempt == 3:
                raise
        else:
            tracker.pending = False
            return


class SharedCohortStore(CohortVersions):
    def __init__(self, repository=GitHubCheckpointStore.shared_repository, *, wait_for_quota=False,
                 quota_metadata_fallback=False):
        GitHubCheckpointStore.__init__(self, repository, wait_for_quota=wait_for_quota,
                                      quota_metadata_fallback=quota_metadata_fallback)

    def prepare_launch(self, pipeline, execution, cohorts):
        cohorts = tuple(cohorts)
        if (not re.fullmatch(r'pipeline-[1-9][0-9]*', pipeline)
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', execution)
                or any(cohort not in self.cohorts for cohort in cohorts)):
            raise ValueError('Invalid pipeline/cohort execution identity')

        def register(index):
            if pipeline in index['pipelines']:
                return False
            index['pipelines'][pipeline] = dict(execution=execution, cohorts={})
            return True

        self.update_index(register)
        index = self._read_index('index.json', self.ref('heads/main'))
        execution = index['pipelines'][pipeline]['execution']
        return {cohort: self.open_run(pipeline, execution, cohort) for cohort in cohorts}

    @staticmethod
    def encode(document):
        return json.dumps(document, sort_keys=True).encode()

    def ref(self, name):
        try:
            return self._api('/git/ref/' + name)['object']['sha']
        except HTTPError as error:
            if error.code != 404:
                raise
            return None

    def tree(self, commit):
        return self._api('/git/commits/' + commit)['tree']['sha']

    def pipeline_cohorts(self, pipeline_key, execution_id):
        head = self.ref('heads/main')
        version = self._read_index('index.json', head)['pipelines'][pipeline_key]
        if version['execution'] != execution_id:
            raise ValueError('Wrong pipeline execution')
        for cohort, reference in version['cohorts'].items():
            if (cohort not in self.cohorts or reference['branch'] != 'cohort/' + cohort
                    or not re.fullmatch('[0-9a-f]{40}', reference['commit'])):
                raise ValueError('Invalid pinned cohort reference')
        return version['cohorts']

    def advance(self, ref, commit):
        self._api('/git/refs/' + ref, payload=dict(sha=commit, force=False), method='PATCH')

    def update_index(self, edit, *, before_push=None):
        for attempt in range(5):
            head = self.ref('heads/main')
            index = self._read_index('index.json', head)
            if not edit(index):
                return attempt
            commit, _ = self._commit(head, self.tree(head), {'index.json': self.encode(index)},
                                     'Update pinned pipeline cohort versions')
            if before_push is not None and not attempt:
                before_push()
            try:
                self.advance('heads/main', commit)
            except HTTPError as error:
                if error.code not in (409, 422) or self.ref('heads/main') == head:
                    raise
            else:
                return attempt
        raise RuntimeError('Shared cohort index changed repeatedly; retry publication')

    def open_run(self, pipeline, execution, cohort):
        if (not re.fullmatch(r'pipeline-[1-9][0-9]*', pipeline)
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', execution)
                or cohort not in self.cohorts):
            raise ValueError('Invalid pipeline/cohort execution identity')
        identity = dict(pipeline=pipeline, execution=execution, cohort=cohort)
        branch = f'runs/{pipeline}/{execution}/{cohort}'
        head = self.ref('heads/' + branch)
        index = self._read_index('index.json', self.ref('heads/main'))
        prior = index['pipelines'].get(pipeline)
        if prior and prior['execution'] != execution:
            raise ValueError('Pipeline key is already bound to another execution')
        published = prior['cohorts'].get(cohort) if prior else None
        if head is None:
            base = published['commit'] if published else self.ref('heads/cohort/' + cohort)
            document = (self._read_index('run.json', base) if published and published.get('tag')
                        else dict(identity, experiments={}))
            head, _ = self._commit(base, self.tree(base), {'run.json': self.encode(document)},
                                   f'Open {branch}')
            try:
                self._api('/git/refs', payload=dict(ref='refs/heads/' + branch, sha=head))
            except HTTPError as error:
                head = self.ref('heads/' + branch)
                if error.code not in (409, 422) or head is None:
                    raise
        return RunCohort(self, identity, branch, head, published)

    def open_published(self, pipeline, execution, cohort):
        reference = self.pipeline_cohorts(pipeline, execution)[cohort]
        if not reference.get('tag') or self.ref('tags/' + reference['tag']) != reference['commit']:
            raise ValueError('No verified run snapshot for this cohort')
        return RunCohort(self, dict(pipeline=pipeline, execution=execution, cohort=cohort),
                         reference['branch'], reference['commit'], reference)


class RunCohort:
    def __init__(self, store, identity, branch, head, prior):
        self.store, self.identity, self.branch, self.head, self.prior = store, identity, branch, head, prior
        document = store._read_index('run.json', head)
        if any(document[key] != value for key, value in identity.items()):
            raise ValueError('Run snapshot belongs to another execution')
        self.experiments = document['experiments']

    def recovery_search(self, experiment_key, directory, commit):
        if self.identity['pipeline'] != 'pipeline-155' or self.identity['cohort'] != 'S2T':
            raise ValueError('Recovery snapshot is scoped to Pipeline 155 S2T')
        allocator, threat, position = experiment_key.split('/')
        labels = {'adaptive': 'Adversarial_Adaptive', 'markov': 'Adversarial_Markov',
                  'stochastic': 'Stochastic_Random'}
        if allocator != 'Dynamic' or position != '9' or threat not in labels:
            return None
        tag = f"recovery/pipeline-155/{self.identity['execution']}/S2T/{commit}"
        if self.store.ref('tags/' + tag) != commit:
            raise ValueError('Recovery snapshot tag differs')
        manifest = self.store._read_index('recovery/Dynamic/manifest.json', commit)
        if any(manifest.get(key) != value for key, value in self.identity.items()) or manifest.get('allocator') != allocator:
            raise ValueError('Recovery manifest identity differs')
        entries = []
        for relative, reference in manifest['files'].items():
            component, day, filename = relative.split('/')
            if reference['path'] != 'recovery/Dynamic/' + relative:
                raise ValueError('Recovery artifact path differs')
            if f'-Dynamic_{labels[threat]}-' in filename:
                entries.append(dict(reference, path=f'quantum_data_lake/{component}/{day}/{filename}',
                                    original_path=reference['path']))
        cache = directory / f'{commit}-{threat}'
        cache.mkdir(exist_ok=True)
        return _RunCheckpointSearch(self.store, commit, entries, cache)

    def checkpoint_search(self, experiment_key, directory):
        if not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[1-9][0-9]*', experiment_key):
            raise ValueError('Expected allocator/threat/experiment-number')
        record = self.experiments.get(experiment_key, {})
        entries = []
        for component, references in (
            ('framework_state', [record['state']] if record.get('state') else []),
            ('model_state', record.get('models', {}).values()),
        ):
            for reference in references:
                filename = reference['path'].rsplit('/', 1)[-1]
                if not reference['path'].startswith(f'experiments/{experiment_key}/'):
                    raise ValueError('Checkpoint path belongs to another experiment')
                entries.append(dict(reference, path=f'quantum_data_lake/{component}/pinned/{filename}',
                                    original_path=reference['path']))
        cache_key = hashlib.sha256(f'{self.head}:{experiment_key}'.encode()).hexdigest()
        cache = directory / cache_key
        cache.mkdir(exist_ok=True)
        return _RunCheckpointSearch(self.store, self.head, entries, cache)

    def read(self, key, kind):
        item = self.experiments.get(key, {}).get(kind)
        if item is None:
            return None
        return self.store.read(self.head, item['path'], item['size'], item['sha256'])

    def _adopt_run(self, current):
        self.head, self.branch = current.head, current.branch
        self.prior, self.experiments = current.prior, current.experiments

    def refresh(self):
        branch = 'runs/{pipeline}/{execution}/{cohort}'.format(**self.identity)
        head = self.store.ref('heads/' + branch)
        if head is None:
            raise LookupError('Registered cohort run branch is unavailable')
        if head != self.head or branch != self.branch:
            self._adopt_run(self.store.open_run(**self.identity))

    def publish_finished(self, key, checkpoint, *, log=None, models=None, evaluator=None):
        from daqr.config.experiment_reservations import claim_experiment, release_experiment

        reservation = claim_experiment(self.store, self.identity, '_publish', self.head)
        if reservation is None:
            raise RuntimeError('Another worker is publishing this cohort; retain staging and retry')
        try:
            latest = self.store.open_run(**self.identity)
            if (latest.prior and latest.head != latest.prior['commit']
                    and latest.head != getattr(self, '_pending_finished_head', None)):
                raise RuntimeError('Cohort has unpublished work; reconcile it before updating the pin')
            self._adopt_run(latest)
            self.save_finished(key, checkpoint, log=log, models=models, evaluator=evaluator)
            self._pending_finished_head = self.head
            self.publish()
            self._pending_finished_head = None
        finally:
            try:
                release_experiment(self.store, reservation)
            except Exception as error:
                print(f'{reservation}: publication reservation cleanup pending — {error}', flush=True)

    def read_model_addition(self, key, model):
        record = self.experiments[key]
        item = record.get('modelResults', {}).get(model)
        if item is None:
            return None
        if item['stateSha256'] != record['state']['sha256']:
            raise ValueError(f'Model result is not for the pinned runner: {key}/{model}')
        return self.store.read(self.head, item['path'], item['size'], item['sha256'])

    @staticmethod
    def reconstructed_state(key, recovered, body):
        if recovered.get('kind') != 'completed-results-only' or not 0 < len(body) <= 50 * 1024**2:
            raise ValueError('Expected a runner reconstructed from pinned results')
        return dict(path=f'experiments/{key}/reconstructed-runner.pkl', size=len(body),
                    sha256=hashlib.sha256(body).hexdigest(), reconstructedFrom=recovered['sha256'])

    def save_model_additions(self, additions, *, reconstructed=None):
        experiments, files, references = dict(self.experiments), {}, []
        for key, body in (reconstructed or {}).items():
            if not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[1-9][0-9]*', key):
                raise ValueError('Invalid reconstructed experiment identity')
            record = experiments[key]
            reference = self.reconstructed_state(key, record['recoveredState'], body)
            if 'state' not in record:
                experiments[key] = {**record, 'state': reference}
                files[reference['path']] = body
                references.append(reference)
            elif record['state'] != reference:
                raise ValueError(f'Refusing to replace a pinned runner: {key}')
        for key, model, state_sha, data in additions:
            if (not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[1-9][0-9]*', key)
                    or not re.fullmatch(r'[A-Za-z0-9_-]+', model)):
                raise ValueError('Invalid experiment or model identity')
            record = experiments[key]
            if record.get('state', {}).get('sha256') != state_sha:
                raise ValueError(f'Original runner changed: {key}')
            path = f'experiments/{key}/model-results/{model}.pkl.gz'
            reference = dict(path=path, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                             stateSha256=state_sha)
            supplements = dict(record.get('modelResults', {}))
            if model in supplements:
                if supplements[model] != reference:
                    raise ValueError(f'Refusing to replace an existing model result: {key}/{model}')
                continue
            supplements[model] = reference
            experiments[key] = {**record, 'modelResults': supplements}
            files[path] = data
            references.append(reference)
        if not files:
            return False
        files['run.json'] = self.store.encode(dict(self.identity, experiments=experiments))
        head, _ = self.store._commit(self.head, self.store.tree(self.head), files, 'Add missing model results')
        for item in references:
            self.store.read(head, item['path'], item['size'], item['sha256'])
        self.store.advance('heads/' + self.branch, head)
        self.head, self.experiments = head, experiments
        return True

    def save_finished(self, key, checkpoint, log=None, *, models=None, evaluator=None):
        if not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[1-9][0-9]*', key):
            raise ValueError('Expected allocator/threat/experiment-number')
        files, record = {}, dict(self.experiments.get(key, {}))
        if checkpoint is None:
            if not record.get('state') or models is not None:
                raise ValueError('Metadata updates require an existing experiment checkpoint')
        elif checkpoint.suffix != '.pkl':
            raise ValueError('Expected an original experiment checkpoint')
        for kind, source in (('state', checkpoint), ('log', log)):
            if source is None:
                continue
            if not 0 < source.stat().st_size <= 50 * 1024**2:
                raise ValueError(f'Invalid experiment {kind} size')
            data = source.read_bytes()
            if kind == 'log':
                data.decode('utf-8')
            digest = hashlib.sha256(data).hexdigest()
            if record.get(kind) is not None:
                if record[kind]['sha256'] == digest:
                    continue
                if kind != 'log':
                    raise ValueError(f'Refusing to replace existing experiment {kind}')
            path = f'experiments/{key}/{source.name if kind == "state" else "experiment.log"}'
            files[path] = data
            record[kind] = dict(path=path, size=len(data), sha256=digest)
        if models is not None:
            model_records = dict(record.get('models', {}))
            for name, source in models.items():
                if name != source.name or not re.fullmatch(r'[^/\\\x00-\x1f]+\.pkl', name):
                    raise ValueError('Exact original model filename required')
                if not 0 < source.stat().st_size <= 50 * 1024**2:
                    raise ValueError('Invalid model checkpoint size')
                data = source.read_bytes()
                path = f'experiments/{key}/models/{name}'
                reference = dict(path=path, size=len(data), sha256=hashlib.sha256(data).hexdigest())
                if name in model_records and model_records[name] != reference:
                    raise ValueError('Refusing to replace a published model checkpoint')
                if name not in model_records:
                    files[path] = data
                model_records[name] = reference
            record['models'] = model_records
        previous = self.experiments.get(key)
        if evaluator is not None:
            record['evaluator'] = evaluator
        if not files and record == previous:
            return False
        record.setdefault('log', None)
        experiments = {**self.experiments, key: record}
        files['run.json'] = self.store.encode(dict(self.identity, experiments=experiments))
        head, _ = self.store._commit(self.head, self.store.tree(self.head), files, f'Save {key}')
        self.store.advance('heads/' + self.branch, head)
        self.head, self.experiments = head, experiments
        return True

    def publish(self, *, before_push=None):
        if not self.experiments or self.store.ref('heads/' + self.branch) != self.head:
            raise ValueError('Publish only a current, nonempty run branch')
        pipeline, execution, cohort = (self.identity[key] for key in ('pipeline', 'execution', 'cohort'))
        tag = f'versions/{pipeline}/{execution}/{cohort}/{self.head}'
        if self.store.ref('tags/' + tag) is None:
            try:
                self.store._api('/git/refs', payload=dict(ref='refs/tags/' + tag, sha=self.head))
            except HTTPError as error:
                if error.code not in (409, 422) or self.store.ref('tags/' + tag) != self.head:
                    raise
        if self.store.ref('tags/' + tag) != self.head:
            raise ValueError('Immutable snapshot tag does not match its commit')
        reference = dict(branch='cohort/' + cohort, commit=self.head, tag=tag)

        def edit(index):
            entry = index['pipelines'].setdefault(pipeline, dict(execution=execution, cohorts={}))
            if entry['execution'] != execution:
                raise ValueError('Pipeline key is already bound to another execution')
            current = entry['cohorts'].get(cohort)
            if current == reference:
                return False
            if current != self.prior:
                raise ValueError('Cohort version changed; refusing to replace a newer snapshot')
            entry['cohorts'][cohort] = reference
            return True

        retries = self.store.update_index(edit, before_push=before_push)
        for attempt in range(4):
            observed = self.store.pipeline_cohorts(pipeline, execution).get(cohort)
            if observed == reference:
                self.prior = reference
                return retries
            if observed != self.prior or attempt == 3:
                raise ValueError('Published cohort version failed readback')
            time.sleep(2 ** attempt)


class _RunCheckpointSearch(CohortCheckpointSearch):
    def lookup(self, component, filename):
        key = (component, filename)
        matches = self.entries.get(key, [])
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError('Ambiguous pinned checkpoint: ' + filename)
        if key not in self.staged:
            reference = dict(matches[0], path=matches[0]['original_path'])
            directory = self.directory / component
            directory.mkdir(exist_ok=True)
            path = directory / filename
            if path.is_file():
                data = path.read_bytes()
                if len(data) != reference['size'] or hashlib.sha256(data).hexdigest() != reference['sha256']:
                    raise ValueError('Cached checkpoint integrity check failed')
            else:
                path = self.store.stage(self.commit, reference, directory)
            self.staged[key] = path
        return str(self.staged[key])
