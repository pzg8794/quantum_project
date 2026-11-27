# Routing fairness mediation pilot

The routing policy still proposes a route. An opt-in mediator can redirect an exploitation decision to an eligible, less-used route when its observed service score is close to the proposed route's score. The selected route then goes through the original action selection, execution, and learning path. Exploration is unchanged.

The pilot uses only historical service and route-use counts. It does not see the current disruption mask or future rewards. The score guard limits a drop in *estimated* service; it does not guarantee a bound on realized reward.

Open [Routing Fairness Mediation Pilot](../../notebooks/Routing_Fairness_Mediation_Pilot.ipynb) with the framework's `.quantum` kernel. It is the executable reference for the matched smoke test. The native configuration accepts `routing_fairness_mediator=RoutingFairnessMediator(max_score_loss=0.05)`; the default is off. Run control and mediated cases with separate execution identities and checkpoint directories. Resume only verified checkpoints from the same arm using the [shared Git resume guide](GIT_EXPERIMENT_RESUME.md). Other models and existing runs are not opted in.

Measure route selection balance and realized reward separately. This checks equitable use of comparable routes, not fairness for protected groups or a guarantee of better performance across threats.

In the 64-frame fixture, both runs start with the same route histories and random seed. Both routes lose service every eighth frame. The unmediated policy selected routes 60 and 4 times; the mediated policy selected each 32 times. Both earned 56 total reward.

The native 128-frame smoke test exercised the full model-process runner, four completed runner checkpoints, and eight fairness outcomes. Baseline selected routes `[116, 4, 3, 5]` in both arms; Stochastic selected `[117, 4, 4, 3]`. Reward was unchanged within each threat. This confirms the native execution and fairness-artifact path, not a fairness improvement. No Git, Drive, or prepared-dataset registration is performed by the isolated notebook. Before scaling, test multiple seeds with controlled unequal routes and independent disruptions.

## Working branch reference

- The pilot uses the same native evaluator and model process path as resumed work. It does not re-implement routing, winner calculation, or fairness exports.
- Registered executions use the existing experiment reservation, pinned checkpoint readback, and missing-model resume paths. Keep control and mediated executions separate, including each experiment's Oracle reference.
- Verified Git runner checkpoints are independent of optional evaluator backup and dashboard status publication. A backup warning does not make a saved runner result unverified.
- The [local dashboard](http://127.0.0.1:8791/index.html?pipelineSource=git#fairness/simulation-comparisons) is the browser reference. Run Pipelines and analysis are served from the same port.
