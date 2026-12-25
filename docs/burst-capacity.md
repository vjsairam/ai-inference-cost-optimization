# Can the spare GPU be switched off?

**Hold the production change.** The [T5 evidence](../results/published/20260823T141339Z-8d3374c4-t5-autoscale/README.md) completed 45,000 requests with zero errors. One replica served the load while the second was starting, which took all but about the last 38 seconds of the run. Its 94.33% quality rate missed the premium 95% threshold. Both GPU nodes were provisioned for the test. Reducing a replica count alone would have left both nodes billable.

The first decision is whether a single replica can absorb the actual peak until help arrives. The recorded scale decision took about 10 seconds. The pod took another 460 seconds to become ready. [The image pull](../results/published/20260823T141339Z-8d3374c4-t5-autoscale/operator/events-final.json) accounted for 278.286 seconds. Even if that entire interval disappeared, an otherwise identical start would take about 192 seconds from first demand. That is a sensitivity calculation. A new node would introduce additional delay.

## Planning comparison

Run from the repository root with the locked Python environment.

```sh
uv run python -m inference_gateway.benchmark.capacity
uv run python -m inference_gateway.benchmark.burst --mode private --seconds 30 --rps 10
uv run python -m inference_gateway.benchmark.burst --mode managed --seconds 30 --rps 10
```

[The 48-row model](decision-brief/capacity-model.csv) uses [explicit assumptions](../config/capacity.example.yaml). It offers 100 requests per second to a hypothetical replica admitting 75 per second with 0.8 seconds of service latency. It counts each request that completes within six seconds. The spare GPU starts at a chosen time and takes queued work in order. Work that misses the deadline stays queued. The model omits cancellation, batching changes, network variability, retries, utilization-dependent service times and cache contention.

| Policy | On time in 30 seconds, out of 3,000 | On time in 15 minutes, out of 90,000 | Spare capacity assumption |
|---|---:|---:|---|
| One replica | 1,561 | 1,561 | None |
| Two warm | 3,000 | 90,000 | Ready before demand |
| Reactive | 1,561 | 22,622 | Both nodes paid, second replica ready at 470 s |
| Cached image | 1,561 | 64,365 | Both nodes paid, all pull time removed |
| New node | 1,561 | 1,561 | Additional 180 s assumed for provisioning |
| Scheduled | 3,000 | 90,000 | Start 640 seconds before a known peak |

These figures are conditional projections. The SGLang row starts with the same inputs as vLLM to avoid inventing an advantage. Replace each engine's values with matched measurements. In a separate copy of the plan set data_class to public to include the hypothetical managed path. The default restricted plan excludes it. The model never calls a provider.

The window includes 900 seconds before and after the burst. Fixed nodes are billed throughout. New nodes include startup, drain and a cooldown, with a 60-second minimum. Idle cost estimates time outside demand and startup, including any unused part of that minimum, excluding unused headroom during service. Cost per correct task divides GPU or managed spend by expected correct, on-time completions. Zero successful tasks leave the unit cost blank. The model's p95 and p99 describe uncancelled completion times. The live replay records client deadlines. Published View A and View B evidence is unchanged.

## Measure a real deployment

1. Select the workload, approved data class, model revision, hourly rates and acceptance targets. Use the same frozen classification items and record the serving configuration. The private template uses T5 restricted routing. The managed template uses T0 public synthetic data. Comparing prices across those classes requires an explicit policy review.
2. Render one treatment at a time. Review the YAML and validate against the target cluster before changing capacity. Static treatments require the matching number of provisioned GPUs. Use a single static GPU and a separately installed Karpenter controller and approved GPU EC2NodeClass for dynamic nodes. Confirm GPU drivers, labels, credentials, the NVIDIA device plugin, KEDA and Prometheus. The examples below only write files.
3. For image caching, wait for the cache DaemonSet before inducing a scale event. Confirm the new pod uses the cached digest. For scheduled capacity, the example requests two replicas from 08:49 to 09:30 UTC on weekdays. Align it with the approved peak and verify actual node termination. The planner uses an idealized lead time and cooldown. For SGLang use a pinned, compatible image and static replicas. Its autoscaling metric requires separate validation.
4. For a live run provide a trusted HTTPS gateway and GATEWAY_API_KEY via the environment. Pass the URL via --gateway. Without that argument the CLI always uses in-process mock adapters. Keep credentials, actual URLs, customer inventory and raw records outside Git. Only start billable work with an approved cap, stop time and teardown plan.
5. Collect acquisition, node Ready, pod creation, image pull, model Ready, first successful request, queue recovery and termination timestamps. Repeat each treatment in varied order at least three times. Record CPU, GPU and memory utilization, cache state, provider charges, and billed node lifetimes. Confirm the queue drained and the spare node was released. Reconcile each summary with the corresponding billed intervals.

```sh
mkdir -p results/local
uv run python scripts/render_capacity.py two-warm > results/local/warm.yaml
uv run python scripts/render_capacity.py cached > results/local/cached.yaml
uv run python scripts/render_capacity.py node-cold --node-class lab-l4 > results/local/cold.yaml
uv run python scripts/render_capacity.py scheduled --node-class lab-l4 > results/local/scheduled.yaml
uv run python scripts/render_capacity.py one --engine sglang --image "$SGLANG_PIN" > results/local/sglang.yaml
```

The runner accepts 30, 120, 300 and 900 seconds, with a 100,000-arrival cap and a one-second smoke option. Each arrival has an absolute deadline including time waiting for a client slot. Inspect p95 dispatch lag for load-generator saturation. Use the scenario's existing TTFT, total latency, quality and error thresholds. The CLI exits 2 on a failed check. Successful mock or individual gateway runs never establish publishability.

Each output directory contains settings.json, arrivals.jsonl and summary.json. For real runs, supply a separate ledger with the run's exact started value, one record per node lifetime and decimal USD amounts. Include the control-plane premium where applicable in other_usd. The private example below illustrates the schema.

```json
{"started":"REPLACE_WITH_RUN_ID","live_backend":true,"nodes":[{"name":"gpu-1","billed_seconds":3600,"idle_seconds":300,"hourly_usd":"0.8048"}],"managed_usd":"0","other_usd":"0.60"}
```

```sh
uv run python -m inference_gateway.benchmark.burst_cost "$RUN/summary.json" "$RUN/ledger.json"
```

For managed-only billing use an empty node list and the provider charge. Reconciliation rejects in-process mock runs, mixed billing and mismatched identifiers. The runner cannot tell a real backend from a mock behind an HTTPS endpoint, so the ledger must set live_backend to true. Set it only after checking what the gateway routed to. Verify the input amounts against invoices. The historical Terraform default is EKS 1.34 and the old cost file assumes standard support. Review the [current calendar](https://docs.aws.amazon.com/eks/latest/userguide/kubernetes-versions.html) and [control-plane pricing](https://aws.amazon.com/eks/pricing/) before creating a new cluster. The original 2026-08-17 rate file remains a historical snapshot.

## Local validation

Five [wall-clock replays](decision-brief/mock-replays.csv) at commit 5041f38 completed all 3,600 requests. Both routes used synthetic provider adapters that return the expected target. Each run checked absolute arrival times, provider selection, deadlines, output correctness and latency percentiles. The five runs overlapped on one CPU host and cannot measure GPU capacity or compare inference speed.

| Mock route | Duration | Arrivals per second | Correct |
|---|---:|---:|---:|
| Private | 30 s | 10 | 300 |
| Managed | 30 s | 10 | 300 |
| Private | 120 s | 5 | 600 |
| Private | 300 s | 2 | 600 |
| Private | 900 s | 2 | 1,800 |

A separate loopback HTTPS test accepted a trusted lab certificate on each route and rejected an untrusted leaf and invalid credentials. The automated long-schedule tests also support a virtual arrival clock. The GPU treatments have been rendered and checked locally. A comparable live GPU or managed-provider burst measurement remains open.
