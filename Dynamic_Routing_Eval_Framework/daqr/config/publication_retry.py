"""In-process publication retries; callers own native files and path-only callbacks."""
from collections import OrderedDict
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import errno
from http.client import IncompleteRead, RemoteDisconnected
import logging
import math
import re
import socket
from threading import Condition, Thread, TIMEOUT_MAX
from time import monotonic, time
from urllib.error import HTTPError, URLError

from .pipeline_backup_index import GitHubUnavailable, github_rate_limit

try:
    from googleapiclient.errors import HttpError as GoogleHttpError
except ImportError:
    GoogleHttpError = ()


def retryable_publication_error(error):
    """Classify transport/quota failures, retaining only numeric provider hints.

    Validation, identity and local filesystem failures are not transport errors.
    No response body is consumed and no notebook publisher is imported.
    """
    if isinstance(error, GitHubUnavailable):
        delay = getattr(error, 'delay', 0)
    elif isinstance(error, (HTTPError, GoogleHttpError) if GoogleHttpError else HTTPError):
        status = error.code if isinstance(error, HTTPError) else error.resp.status
        if status not in (401, 403, 429, 500, 502, 503, 504):
            return False
        headers = error.headers if isinstance(error, HTTPError) else error.resp
        headers = {key.lower(): str(value).strip() for key, value in (headers or {}).items()}
        limit = github_rate_limit(status, headers)
        delay = limit.delay if limit is not None else 0
        hint = headers.get('retry-after', '')
        try:
            seconds = float(hint)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(hint).timestamp() - time()
            except (ValueError, TypeError, OverflowError):
                seconds = 0
        if math.isfinite(seconds):
            delay = max(delay, seconds)
    elif isinstance(error, URLError):
        return retryable_publication_error(error.reason) if isinstance(error.reason, Exception) else False
    else:
        return (isinstance(error, (TimeoutError, ConnectionError, socket.gaierror,
                                  IncompleteRead, RemoteDisconnected))
                or isinstance(error, OSError) and error.errno in (
                    errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.ETIMEDOUT))
    for hint in (getattr(error, 'retry_after', 0), getattr(error, 'delay', 0), delay):
        try:
            seconds = float(hint)
            if math.isfinite(seconds) and seconds > 0:
                delay = max(float(delay), seconds)
        except (TypeError, ValueError, OverflowError):
            pass
    if delay > 0:
        try:
            error.retry_after = delay
        except (AttributeError, TypeError):
            pass
    return True


@dataclass
class _Job:
    provider: str
    key: str
    callback: object
    retryable: object
    ready_at: float
    next_delay: float
    state: str = 'pending'
    attempts: int = 0
    last_delay: float = 0
    error_type: str = None
    classifier_error: str = None


class PublicationRetryScheduler:
    """One daemon thread per named provider/lane, not a service or a durable queue.

    ``submit`` never waits for publication. Jobs must close over paths, not data.
    Exact (provider, key) duplicates are rejected while their record is retained.
    At capacity, the oldest settled record is evicted; active jobs are never
    evicted. The caller retains native files and may submit them again later.
    No callback result, exception message or traceback is retained. Exception
    types remain in bounded status records, including after a successful retry.
    The exponential component is capped; explicit retry_after/delay minimums
    may exceed the cap. Only explicit drain/close calls wait for publication.
    """

    def __init__(self, *, min_delay=2, max_delay=60, max_jobs=256, max_lanes=8, logger=None):
        if (not math.isfinite(min_delay) or not math.isfinite(max_delay)
                or not 0 < min_delay <= max_delay):
            raise ValueError('Finite positive publication retry bounds required')
        if type(max_jobs) is not int or max_jobs < 1 or type(max_lanes) is not int or max_lanes < 1:
            raise ValueError('Positive publication metadata bounds required')
        self.min_delay, self.max_delay = min_delay, max_delay
        self.max_jobs, self.max_lanes = max_jobs, max_lanes
        self._logger = logger if logger is not None else logging.getLogger(__name__)
        self._condition = Condition()
        self._jobs = OrderedDict()
        self._threads = {}
        self._stopped = False

    def submit(self, provider, job_key, callback, retryable):
        """Admit without waiting; False means duplicate, full, or stopped.

        ``callback()`` performs publication only; ``retryable(error)`` decides
        whether to retry it. Both run on this provider's thread, outside locks.
        """
        if not isinstance(provider, str) or not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,80}', provider):
            raise ValueError('Bounded provider/lane name required')
        if not isinstance(job_key, str) or not 0 < len(job_key) <= 512:
            raise ValueError('Bounded exact publication job key required')
        if not callable(callback) or not callable(retryable):
            raise TypeError('Publication callback and retry classifier required')
        identity = (provider, job_key)
        with self._condition:
            if self._stopped or identity in self._jobs:
                return False
            if provider not in self._threads and len(self._threads) >= self.max_lanes:
                return False
            if len(self._jobs) >= self.max_jobs:
                settled = next((key for key, job in self._jobs.items()
                                if job.state not in ('pending', 'running')), None)
                if settled is None:
                    return False
                del self._jobs[settled]
            self._jobs[identity] = _Job(provider, job_key, callback, retryable,
                                        monotonic(), self.min_delay)
            if provider not in self._threads:
                thread = Thread(target=self._run, args=(provider,),
                                name='publication-retry-' + provider, daemon=True)
                self._threads[provider] = thread
                thread.start()
            self._condition.notify_all()
            return True

    def status(self, provider, job_key):
        """Return detached metadata, or None after eviction/non-admission.

        ``running`` describes publication only, never scientific computation.
        """
        with self._condition:
            job = self._jobs.get((provider, job_key))
            if job is None:
                return None
            return dict(provider=job.provider, key=job.key, state=job.state,
                        attempts=job.attempts, last_delay=job.last_delay,
                        next_delay=job.next_delay, error_type=job.error_type,
                        classifier_error=job.classifier_error,
                        retry_in=max(0, job.ready_at - monotonic()) if job.state == 'pending' else None)

    def drain(self, timeout=None):
        """Wait explicitly until no pending/running jobs; failures count as settled."""
        with self._condition:
            return self._condition.wait_for(lambda: not any(
                job.state in ('pending', 'running') for job in self._jobs.values()), timeout)

    def stop(self):
        """Stop admission/retries without waiting, interrupting callbacks or deleting files."""
        with self._condition:
            self._stopped = True
            for job in self._jobs.values():
                if job.state == 'pending':
                    job.state = 'stopped'
                    job.callback = job.retryable = None
            self._condition.notify_all()

    def close(self, *, drain=True, timeout=None):
        """Explicit end boundary: optionally drain, then stop and join within timeout.

        A timeout stops further retries but cannot interrupt an active callback;
        False means draining or joining did not finish within the deadline.
        """
        deadline = None if timeout is None else monotonic() + max(0, timeout)
        drained = not drain or self.drain(timeout)
        self.stop()
        with self._condition:
            threads = tuple(self._threads.values())
        for thread in threads:
            thread.join(None if deadline is None else max(0, deadline - monotonic()))
        return drained and all(not thread.is_alive() for thread in threads)

    @staticmethod
    def _error_type(error):
        return re.sub(r'[^A-Za-z0-9_.-]', '_', type(error).__name__)[:80]

    def _attempt(self, job):
        try:
            job.callback()
            return False, None, None, 0
        except Exception as error:
            error_type = self._error_type(error)
            try:
                retry = bool(job.retryable(error))
            except Exception as classification_error:
                return False, error_type, self._error_type(classification_error), 0
            delay = job.next_delay
            if retry:
                for name in ('retry_after', 'delay'):
                    try:
                        hint = float(getattr(error, name, 0))
                        if math.isfinite(hint):
                            delay = max(delay, hint)
                    except Exception:
                        pass
            return retry, error_type, None, delay if retry else 0

    def _run(self, provider):
        while True:
            with self._condition:
                while not self._stopped:
                    job = min((job for job in self._jobs.values()
                               if job.provider == provider and job.state == 'pending'),
                              key=lambda job: job.ready_at, default=None)
                    if job is None:
                        self._condition.wait()
                    else:
                        remaining = job.ready_at - monotonic()
                        if remaining <= 0:
                            job.state = 'running'
                            job.attempts += 1
                            break
                        self._condition.wait(min(remaining, TIMEOUT_MAX))
                else:
                    return
            retry, error_type, classifier_error, delay = self._attempt(job)
            with self._condition:
                if error_type is not None:
                    job.error_type, job.classifier_error = error_type, classifier_error
                if retry and not self._stopped:
                    job.state = 'pending'
                    job.last_delay = delay
                    job.ready_at = monotonic() + delay
                    job.next_delay = min(self.max_delay, job.next_delay * 2)
                else:
                    job.state = 'stopped' if retry else ('failed' if error_type is not None else 'succeeded')
                    job.callback = job.retryable = None
                    if error_type is None:
                        job.next_delay = self.min_delay
                self._condition.notify_all()
            if error_type is not None:
                try:
                    self._logger.warning('Publication provider=%s error=%s retry=%s delay=%.3fs',
                                         provider, error_type, retry and not self._stopped, delay)
                except Exception:
                    pass
