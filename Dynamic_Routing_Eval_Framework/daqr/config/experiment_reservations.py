import re
import time
from urllib.error import HTTPError
from urllib.parse import quote


def claim_experiment(store, identity, key, head):
    pipeline, execution, cohort = (identity[field] for field in ('pipeline', 'execution', 'cohort'))
    if (not re.fullmatch(r'pipeline-[1-9][0-9]*', pipeline)
            or not re.fullmatch(r'[A-Za-z0-9_-]+', execution)
            or not re.fullmatch(r'[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*', cohort)
            or not re.fullmatch(r'(?:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[1-9][0-9]*|_publish)', key)):
        raise ValueError('An exact experiment or cohort publication key is required')
    ref = f'heads/backfill-active/{pipeline}/{execution}/{cohort}/{key}'
    try:
        store._api('/git/refs', payload={'ref': 'refs/' + ref, 'sha': head}, method='POST')
    except HTTPError as error:
        if error.code in (409, 422) and store.ref(ref):
            return None
        raise
    return ref


def release_experiment(store, ref):
    try:
        store._api('/git/refs/' + quote(ref, safe='/'), method='DELETE')
    except HTTPError as error:
        if error.code != 404:
            raise


def legacy_runner_active(heartbeat, execution, *, now=None):
    if heartbeat.get('state') != 'running':
        return False
    if heartbeat.get('execution') == execution and heartbeat.get('experimentReservations') is True:
        return False
    if heartbeat.get('reporting') == 'cohort-boundary':
        return True
    now = time.time() if now is None else now
    return now - heartbeat.get('updated', 0) < heartbeat.get('heartbeatTimeout', 180)
