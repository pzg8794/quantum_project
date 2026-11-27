from copy import deepcopy
import re

from cohort_run_publication import SharedCohortStore


class RegisteredExecutionCohortStore(SharedCohortStore):
    """Read and publish one registered execution without selecting it globally."""

    def __init__(self, pipeline, execution, **options):
        super().__init__(**options)
        self.pipeline = pipeline
        self.execution = execution
        self.canonical = SharedCohortStore(**options)

    def _project(self, document):
        selected = document['pipelines'][self.pipeline]
        source = selected if selected['execution'] == self.execution else selected['versions'][self.execution]
        if source['execution'] != self.execution or not isinstance(source['cohorts'], dict):
            raise ValueError('Registered execution checkpoint scope differs')
        result = deepcopy(document)
        result['pipelines'][self.pipeline].update(execution=self.execution, cohorts=deepcopy(source['cohorts']))
        return result

    def _read_index(self, path, commit):
        document = super()._read_index(path, commit)
        return self._project(document) if path == 'index.json' else document

    def pipeline_cohorts(self, pipeline_key, execution_id):
        if (pipeline_key, execution_id) != (self.pipeline, self.execution):
            raise ValueError('Wrong registered pipeline execution')
        pins = self._read_index('index.json', self.ref('heads/main'))['pipelines'][self.pipeline]['cohorts']
        for cohort, reference in pins.items():
            if (cohort not in self.cohorts or reference['branch'] != 'cohort/' + cohort
                    or not re.fullmatch(r'[0-9a-f]{40}', reference['commit'])):
                raise ValueError('Invalid pinned cohort reference')
        return pins

    def update_index(self, edit, *, before_push=None):
        def scoped_edit(canonical):
            projected = self._project(canonical)
            previous_cohorts = deepcopy(projected['pipelines'][self.pipeline]['cohorts'])
            if not edit(projected):
                return False
            updated = projected['pipelines'][self.pipeline]
            cohorts = updated['cohorts']
            updated['cohorts'] = previous_cohorts
            if projected != self._project(canonical) or not isinstance(cohorts, dict):
                raise ValueError('Only the registered execution cohort pins may change')
            selected = canonical['pipelines'][self.pipeline]
            if selected['execution'] == self.execution:
                selected['cohorts'] = cohorts
            else:
                selected['versions'][self.execution]['cohorts'] = cohorts
            return True

        return self.canonical.update_index(scoped_edit, before_push=before_push)
