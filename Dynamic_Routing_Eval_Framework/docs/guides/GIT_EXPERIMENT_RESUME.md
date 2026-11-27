# Git-backed experiment resume

Hybrid, Paper and continuation notebooks use the same experiment gate. The gate is
independent of the dashboard and does not change the experiment settings, model
roster, winner calculation or overwrite flag.

| Layer | Existing responsibility |
| --- | --- |
| `MultiRunEvaluator` | Skips already loaded results and advances to the next eligible position |
| `ExperimentArchive` | Reserves an exact position, reads back a newly saved result, and retains unverified staging |
| `RunCohort` | Refreshes the registered Git branch and publishes verified checkpoints without force |
| `TAE_Workflow` | Reports progress; its heartbeat does not grant experiment ownership |

A reservation uses the existing Git key: pipeline, execution, cohort, allocator,
threat and run. An occupied key or unavailable coordination defers that position,
not the rest of the pass. After obtaining a reservation, refresh the run branch
by ref and validate newly published results against the pinned snapshot before
restoring them. Never count an unpublished runner as complete. Cohort publication
is serialized with the existing publication reservation so two writers can keep
each other's checkpoints.

For concurrent launches, use the updated notebook on both hosts with independent
staging. An active legacy runner still blocks a second launch because it does not
take experiment reservations. Updating a file does not change a running kernel.
Keep the notebook's same-host staging lock where present. Release successful
reservations after verified Git readback; if a process dies or leaves unpublished
staging, reconcile the exact position before releasing its reservation. Do not
clear reservations based only on age or a dashboard label.

The P159 missing-model backfill uses this same reservation namespace. Existing
published models and experiment records remain protected. Runs without a Git
experiment archive retain their existing local resume behavior.
