# Automatic publication of completed native sets

Scientific execution and publication have separate lifecycles. A storage,
authentication, Git quota, Drive, dashboard, or publication error must not stop
an unaffected scientific worker or cause a saved model to be executed again.

## Storage contract

- Existing registered executions and their assigned pipeline Drives are reused.
  No alternate campaign identity, synthetic Oracle, or replacement experiment is
  introduced by publication.
- Original evaluator files are stored under the assigned Drive's established
  `quantum_data_lake/framework_state/<execution>/<set>/<day>/` hierarchy. Their
  full bytes and SHA-256 are read back. The corresponding Git backup index names
  the exact Drive location and preserves existing entries.
- Experiment histories are published through `RegisteredExecutionCohortStore`
  into the existing `experiments/<allocator>/<threat>/<position>/` Git hierarchy,
  with immutable cohort pins, original saved results, and the exact evaluator
  reference. Each experiment retains its own saved Oracle result.
- When the archive contains an original native runner, its unchanged pickle is
  also pinned under that experiment's existing `state` reference. Its identity
  and complete saved model results must match the same experiment's evaluator
  row; publishing does not instantiate the runner or execute its models.
- Evaluator-derived records use the existing `completed-results-only` schema.
  They are not labeled original runner checkpoints or reconstructed model
  weights. Full original evaluator/configuration artifacts and any original
  model states remain in the verified whole-set Drive archive.
- The archive, manifest, structured evaluator reference, and experiment pins are
  complementary evidence, not independent scientific executions or trackers.

## Automatic set lifecycle

The existing asynchronous operational relay polls its registered targets every
45 seconds. It admits a set only after its native completion receipt and saved
artifact hashes match. It then:

1. Captures the immutable set without changing the scientific source files.
2. Uploads the archive and manifest to the assigned Drive and verifies complete
   download hashes. Publishes and reads back their private Git references.
3. Publishes the original evaluator and the saved per-experiment histories to
   the established Drive/Git structures, without invoking model training,
   action selection, Oracle generation, or simulation.
4. Removes only the exact closed-set copies authorized by those receipts, after
   checking their identity, hashes or unchanged native metadata, and open-file
   handles. Current/incomplete sets and unrelated files are not cleanup targets.
5. Retains a local and remote archive pointer/proof so native resume recognizes
   already-completed work. Repeated publication skips existing matching results;
   conflicting or unverified records remain pending rather than overwritten.

MEDIUM and HIGH's existing native `verified_archived_receipt` path verifies the
250 original cell receipts and archive proof before returning a completed set,
without reopening evicted raw events or evaluator/model pickle copies. Only
targets explicitly registered with that existing resume capability may evict
backed checkpoint copies. Their small native completion/manifest/result evidence
is retained. LOW retains its state copies because its different native runner
has not been given the MEDIUM/HIGH eviction policy.

## Failure and authentication handling

The native publisher uses `PublicationRetryScheduler` for independent Git and
Drive publication lanes. A failed transport attempt waits 2, 4, 8 seconds and
so on, capped at 60 seconds; provider quota resets and Retry-After values remain
minimum waits even when longer than that cap. These waits happen on publication
threads, never on a learner thread. Other ready publication jobs and the other
provider can continue. Identity, checksum and other validation failures remain
pending for correction rather than being retried as scientific work.

The existing native-set publication CLI uses these lanes inside the already
asynchronous artifact relay. The paper missing-model CLI exposes the same path
with `--background-publication`: it queues native staged batches, continues the
experiment/model loop and drains publication only after its scientific pass.
Pending stages are rediscovered by native resume. The queue is bounded in-memory
coordination, not another scientific tracker or a replacement for native files.
No active worker is hot-patched or restarted merely to load this option.

Publication callbacks read the staged files, retain their experiment identity
and own Oracle, and verify remote readback before cleanup. They never invoke a
learner. Closing the queue or losing connectivity does not authorize deleting
unpublished states. Provider clients remain inside their existing assigned
storage adapters; no new Drive, repository or alternate campaign is created.

Publication retries are independent of science. Pending Git publication does
not invalidate a verified Drive archive. Failed component publication remains
discoverable from the existing archive receipt and is retried on a later poll.
No cleanup is authorized by a status label or aggregate progress count.
For native archived-resume targets, cleanup also waits for the existing Git
archive proof required by that native resume path. This is a cleanup restriction,
not a dependency or pause in the scientific worker. Verified transport scratch
is removed after its assigned-Drive receipt is durably retained, even when a
later component publication or remote cleanup is pending.

The operational Docker authenticator reloads the existing account's credential
store on each token request, coalesces concurrent in-process refreshes, and
retries bounded refresh failures with a fresh SDK authenticator. Artifact tasks
use scoped SDK connections and close only those connections. This avoids keeping
a permanently failed or stale refresh-token instance in the long-lived relay.
Actual revocation or an attended sign-in requirement still requires normal
reauthorization; it must never be hidden or worked around by disabling security.

## Verification

Focused tests cover credential rotation/recovery, connection ownership,
unverified-backup refusal, open-file preservation, idempotent cleanup, conditional
checkpoint-copy eviction, exact set/experiment/model identity, and unchanged
saved Oracle results. Operational acceptance additionally requires actual Git
pin readback, full-byte assigned-Drive checks, native archived-resume verification,
unchanged scientific workers, and live logs. Unit tests alone are not a claim
that every historical set has been migrated.
