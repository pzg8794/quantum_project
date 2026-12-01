import gc
from email.utils import formatdate
import errno
from http.client import IncompleteRead, RemoteDisconnected
from pathlib import Path
from queue import Queue
import tempfile
import socket
from threading import Event, Thread, current_thread
from time import monotonic
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
import weakref

from daqr.config.pipeline_backup_index import GitHubRateLimited, GitHubUnavailable
from daqr.config.publication_retry import PublicationRetryScheduler, retryable_publication_error


class PublicationErrorClassifierTests(unittest.TestCase):
    def test_native_github_errors_are_retryable_and_normalize_hints(self):
        self.assertTrue(retryable_publication_error(GitHubUnavailable('not logged')))
        error = GitHubRateLimited(17)
        self.assertTrue(retryable_publication_error(error))
        self.assertEqual(error.retry_after, 17)
        error.retry_after = 99
        self.assertTrue(retryable_publication_error(error))
        self.assertEqual(error.retry_after, 99)

    def test_urllib_http_statuses_are_explicit_not_all_http_failures(self):
        for status in (401, 403, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.assertTrue(retryable_publication_error(
                    HTTPError('https://private.invalid', status, 'secret', {}, None)))
        for status in (400, 404, 409, 410, 422, 501, 505):
            with self.subTest(status=status):
                self.assertFalse(retryable_publication_error(
                    HTTPError('https://private.invalid', status, 'secret', {}, None)))

    def test_google_http_statuses_and_retry_hint(self):
        try:
            from googleapiclient.errors import HttpError
            from httplib2 import Response
        except ImportError:
            self.skipTest('Optional Google client is not installed')
        for status in (401, 403, 429, 500, 502, 503, 504, 400, 404, 409, 501):
            with self.subTest(status=status):
                error = HttpError(Response({'status': str(status), 'retry-after': '5'}),
                                  b'{"error":{"message":"private response"}}')
                self.assertEqual(retryable_publication_error(error),
                                 status in (401, 403, 429, 500, 502, 503, 504))
                if status in (403, 429):
                    self.assertEqual(error.retry_after, 6)
                elif status in (401, 500, 502, 503, 504):
                    self.assertEqual(error.retry_after, 5)

    def test_github_primary_quota_uses_existing_reset_parser_without_reading_body(self):
        error = HTTPError('https://api.github.com/private', 403, 'quota',
                          {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '10030',
                           'Retry-After': '8'}, Mock())
        with patch('daqr.config.pipeline_backup_index.time.time', return_value=10000):
            self.assertTrue(retryable_publication_error(error))
        self.assertEqual(error.retry_after, 32)
        error.fp.read.assert_not_called()

    def test_retry_after_numeric_date_and_invalid_headers(self):
        for hint, expected in (('7', 7), (formatdate(10020, usegmt=True), 20),
                               ('invalid', None), ('nan', None), ('-1', None)):
            with self.subTest(hint=hint):
                error = HTTPError('https://private.invalid', 503, 'unavailable',
                                  {'Retry-After': hint}, None)
                with patch('daqr.config.publication_retry.time', return_value=10000):
                    self.assertTrue(retryable_publication_error(error))
                self.assertEqual(getattr(error, 'retry_after', None), expected)

    def test_only_network_failures_not_identity_or_local_files_are_retryable(self):
        for error in (socket.gaierror(socket.EAI_AGAIN, 'DNS unavailable'), TimeoutError(),
                      ConnectionError(), ConnectionResetError(), IncompleteRead(b''),
                      RemoteDisconnected(), OSError(errno.ENETUNREACH, 'network down'),
                      URLError(socket.gaierror(socket.EAI_NONAME, 'DNS unavailable')),
                      URLError(TimeoutError())):
            with self.subTest(error=type(error).__name__):
                self.assertTrue(retryable_publication_error(error))
        for error in (ValueError('identity mismatch'), RuntimeError('validation'),
                      FileNotFoundError(), PermissionError(), OSError('local error'),
                      URLError('invalid URL'), TypeError('nontransport')):
            with self.subTest(error=type(error).__name__):
                self.assertFalse(retryable_publication_error(error))

    def test_shared_classifier_drives_background_quota_retry(self):
        scheduler = PublicationRetryScheduler(min_delay=0.001, max_delay=0.005, logger=Mock())
        self.addCleanup(scheduler.close, drain=False, timeout=2)
        attempts = []

        def publish():
            attempts.append(True)
            if len(attempts) == 1:
                raise GitHubRateLimited(0.02)

        self.assertTrue(scheduler.submit('git', 'native-path', publish, retryable_publication_error))
        self.assertTrue(scheduler.close(timeout=2))
        status = scheduler.status('git', 'native-path')
        self.assertEqual(status['state'], 'succeeded')
        self.assertEqual(status['attempts'], 2)
        self.assertEqual(status['last_delay'], 0.02)


class PublicationRetryTests(unittest.TestCase):
    def scheduler(self, **options):
        options.setdefault('logger', Mock())
        scheduler = PublicationRetryScheduler(**options)
        self.addCleanup(lambda: self.assertTrue(scheduler.close(drain=False, timeout=2)))
        return scheduler

    def delayed(self, scheduler, provider='git', key='saved-run'):
        notices = Queue()
        scheduler._logger.warning.side_effect = lambda *args: notices.put(args)

        def publish():
            error = TimeoutError('private response must not be logged')
            error.retry_after = 3600
            raise error

        self.assertTrue(scheduler.submit(provider, key, publish, lambda error: True))
        notices.get(timeout=2)
        return notices

    def test_compute_continues_and_later_ready_job_passes_delayed_job(self):
        scheduler = self.scheduler()
        self.delayed(scheduler)
        computed, published = Event(), Event()

        def compute():
            sum(range(10000))
            computed.set()

        science = Thread(target=compute)
        science.start()
        science.join(2)
        self.assertTrue(computed.is_set())
        self.assertFalse(science.is_alive())
        self.assertTrue(scheduler.submit('git', 'later-ready', published.set, lambda error: False))
        self.assertTrue(published.wait(2))
        self.assertEqual(scheduler.status('git', 'saved-run')['state'], 'pending')
        self.assertEqual(scheduler.status('git', 'saved-run')['attempts'], 1)
        self.assertFalse(scheduler.drain(timeout=0.01))

    def test_git_and_drive_are_independent_with_one_thread_per_lane(self):
        scheduler = self.scheduler()
        git_entered, release, drive_done = Event(), Event(), Event()
        self.addCleanup(release.set)
        observed = []

        def git_publish():
            observed.append(('git', current_thread()))
            git_entered.set()
            release.wait(2)

        def drive_publish():
            observed.append(('drive', current_thread()))
            drive_done.set()

        self.assertTrue(scheduler.submit('git', 'same-key', git_publish, lambda error: False))
        self.assertTrue(git_entered.wait(2))
        self.assertTrue(scheduler.submit('drive', 'same-key', drive_publish, lambda error: False))
        self.assertTrue(drive_done.wait(2))
        self.assertEqual(scheduler.status('git', 'same-key')['state'], 'running')
        self.assertTrue(scheduler.submit('git', 'second', git_publish, lambda error: False))
        release.set()
        self.assertTrue(scheduler.close(timeout=2))
        git_threads = [thread for provider, thread in observed if provider == 'git']
        drive_thread = next(thread for provider, thread in observed if provider == 'drive')
        self.assertEqual(len(git_threads), 2)
        self.assertIs(git_threads[0], git_threads[1])
        self.assertIsNot(git_threads[0], drive_thread)
        self.assertTrue(all(not thread.is_alive() for _, thread in observed))

    def test_backoff_increases_caps_and_resets_after_success(self):
        scheduler = self.scheduler(min_delay=0.01, max_delay=0.04)
        attempts = []

        def publish():
            attempts.append(monotonic())
            if len(attempts) <= 4:
                raise TimeoutError('transient')

        self.assertTrue(scheduler.submit('git', 'first', publish, lambda error: True))
        self.assertTrue(scheduler.drain(2))
        delays = [call.args[-1] for call in scheduler._logger.warning.call_args_list]
        self.assertEqual(delays, [0.01, 0.02, 0.04, 0.04])
        for before, after, delay in zip(attempts, attempts[1:], delays):
            self.assertGreaterEqual(after - before, delay - 0.001)
        status = scheduler.status('git', 'first')
        self.assertEqual(status['state'], 'succeeded')
        self.assertEqual(status['error_type'], 'TimeoutError')
        self.assertEqual(status['next_delay'], 0.01)
        attempts.clear()

        def next_publish():
            attempts.append(monotonic())
            if len(attempts) == 1:
                raise TimeoutError('new job')

        self.assertTrue(scheduler.submit('git', 'second', next_publish, lambda error: True))
        self.assertTrue(scheduler.drain(2))
        self.assertEqual(scheduler._logger.warning.call_args.args[-1], 0.01)

    def test_server_retry_after_and_delay_are_minimums_even_above_cap(self):
        for hints, expected in ((dict(retry_after='0.04'), 0.04),
                                (dict(delay=0.05), 0.05),
                                (dict(retry_after=0.04, delay=0.06), 0.06)):
            with self.subTest(hints=hints):
                scheduler = self.scheduler(min_delay=0.005, max_delay=0.01)
                attempts = []

                def publish():
                    attempts.append(monotonic())
                    if len(attempts) == 1:
                        error = TimeoutError('rate limited')
                        for name, value in hints.items():
                            setattr(error, name, value)
                        raise error

                self.assertTrue(scheduler.submit('drive', 'saved', publish, lambda error: True))
                self.assertTrue(scheduler.drain(2))
                self.assertEqual(scheduler.status('drive', 'saved')['last_delay'], expected)
                self.assertGreaterEqual(attempts[1] - attempts[0], expected - 0.001)

    def test_exact_duplicate_is_rejected_while_running_and_after_success(self):
        scheduler = self.scheduler()
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        invocations = []

        def publish():
            invocations.append(True)
            entered.set()
            release.wait(2)

        self.assertTrue(scheduler.submit('git', 'exact', publish, lambda error: True))
        self.assertTrue(entered.wait(2))
        duplicates = []
        contenders = [Thread(target=lambda: duplicates.append(scheduler.submit(
            'git', 'exact', publish, lambda error: True))) for _ in range(8)]
        for contender in contenders:
            contender.start()
        for contender in contenders:
            contender.join(2)
            self.assertFalse(contender.is_alive())
        self.assertEqual(duplicates, [False] * 8)
        release.set()
        self.assertTrue(scheduler.drain(2))
        self.assertFalse(scheduler.submit('git', 'exact', publish, lambda error: True))
        self.assertEqual(invocations, [True])

    def test_permanent_validation_failure_is_safe_retained_and_does_not_kill_lane(self):
        scheduler = self.scheduler()

        def invalid():
            raise ValueError('Bearer secret-token /private/native/results')

        self.assertTrue(scheduler.submit('drive', 'bad-input', invalid, lambda error: False))
        self.assertTrue(scheduler.drain(2))
        recovered = Event()
        self.assertTrue(scheduler.submit('drive', 'good-input', recovered.set, lambda error: False))
        self.assertTrue(recovered.wait(2))
        self.assertTrue(scheduler.close(timeout=2))
        status = scheduler.status('drive', 'bad-input')
        self.assertEqual(status['state'], 'failed')
        self.assertEqual(status['attempts'], 1)
        self.assertEqual(status['error_type'], 'ValueError')
        status['state'] = 'forged'
        self.assertEqual(scheduler.status('drive', 'bad-input')['state'], 'failed')
        evidence = repr(scheduler._logger.warning.call_args_list) + repr(status)
        self.assertNotIn('secret-token', evidence)
        self.assertNotIn('/private/native', evidence)

    def test_classifier_and_logging_failures_do_not_kill_lane(self):
        logger = Mock()
        logger.warning.side_effect = RuntimeError('logging unavailable')
        scheduler = self.scheduler(logger=logger)

        def publish():
            raise OSError('provider unavailable')

        def classifier(error):
            raise ValueError('invalid classifier')

        self.assertTrue(scheduler.submit('git', 'bad-classifier', publish, classifier))
        self.assertTrue(scheduler.drain(2))
        status = scheduler.status('git', 'bad-classifier')
        self.assertEqual(status['state'], 'failed')
        self.assertEqual(status['error_type'], 'OSError')
        self.assertEqual(status['classifier_error'], 'ValueError')
        self.assertTrue(scheduler.submit('git', 'healthy', lambda: None, classifier))
        self.assertTrue(scheduler.drain(2))
        self.assertEqual(scheduler.status('git', 'healthy')['state'], 'succeeded')

    def test_metadata_is_bounded_callbacks_released_and_unknown_status_is_none(self):
        scheduler = self.scheduler(max_jobs=2, max_lanes=1)
        callback = Mock(return_value=object())
        reference = weakref.ref(callback)
        self.assertTrue(scheduler.submit('git', 'oldest', callback, lambda error: False))
        self.assertTrue(scheduler.drain(2))
        del callback
        gc.collect()
        self.assertIsNone(reference())
        self.delayed(scheduler, key='pending')
        self.assertFalse(scheduler.submit('drive', 'other-lane', lambda: None, lambda error: False))
        self.assertTrue(scheduler.submit('git', 'later', lambda: None, lambda error: False))
        self.assertIsNone(scheduler.status('git', 'oldest'))
        self.assertIsNone(scheduler.status('git', 'unknown'))
        self.assertEqual(len(scheduler._jobs), 2)
        self.assertNotIn('callback', scheduler.status('git', 'pending'))

    def test_full_active_queue_is_not_evicted_or_blocked(self):
        scheduler = self.scheduler(max_jobs=1)
        self.delayed(scheduler)
        self.assertFalse(scheduler.submit('git', 'extra', lambda: None, lambda error: True))
        self.assertEqual(scheduler.status('git', 'saved-run')['state'], 'pending')
        self.assertEqual(len(scheduler._jobs), 1)

    def test_stop_is_nonblocking_does_not_delete_native_files_or_start_queued_job(self):
        scheduler = self.scheduler()
        entered, release, queued = Event(), Event(), Event()
        self.addCleanup(release.set)
        with tempfile.TemporaryDirectory(prefix='publication-retry-test-') as directory:
            native = Path(directory) / 'saved.native'
            native.write_bytes(b'unchanged caller-owned native results')

            def publish():
                entered.set()
                release.wait(2)
                raise TimeoutError('still pending')

            self.assertTrue(scheduler.submit('git', str(native), publish, lambda error: True))
            self.assertTrue(entered.wait(2))
            self.assertTrue(scheduler.submit('git', 'queued', queued.set, lambda error: True))
            scheduler.stop()
            self.assertFalse(release.is_set())
            self.assertFalse(scheduler.close(drain=False, timeout=0))
            self.assertFalse(scheduler.submit('drive', 'late', queued.set, lambda error: True))
            release.set()
            self.assertTrue(scheduler.close(drain=False, timeout=2))
            self.assertFalse(queued.is_set())
            self.assertEqual(scheduler.status('git', 'queued')['state'], 'stopped')
            self.assertEqual(scheduler.status('git', str(native))['state'], 'stopped')
            self.assertEqual(native.read_bytes(), b'unchanged caller-owned native results')

    def test_explicit_close_drains_and_timeout_stops_delayed_retries(self):
        scheduler = self.scheduler(min_delay=0.005, max_delay=0.01)
        attempts = []

        def publish():
            attempts.append(True)
            if len(attempts) == 1:
                raise TimeoutError('transient')

        self.assertTrue(scheduler.submit('git', 'finishing', publish, lambda error: True))
        self.assertTrue(scheduler.close(timeout=2))
        self.assertEqual(attempts, [True, True])
        delayed = self.scheduler()
        self.delayed(delayed)
        self.assertFalse(delayed.close(timeout=0.01))
        self.assertTrue(delayed.close(drain=False, timeout=2))
        self.assertEqual(delayed.status('git', 'saved-run')['state'], 'stopped')


if __name__ == '__main__':
    unittest.main()
