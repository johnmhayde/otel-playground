# distributed tail sampling harness

Tests the `distributed_tail_sampling` processor from the local fork of
opentelemetry-collector-contrib (`../../distributedtailsamplingprocessor`):
three collectors with **no** load-balancing tier make one keep/drop decision
per trace by sharing keeps through Redis. A second profile runs the usual
two-tier setup (`load_balancing` exporter in front of `tail_sampling`) for
comparison.

```
                         k6 (warehouseapi/dev/k6/distributed-sampling.js)
                          |  own traceparent per request, X-Fault: error | latency
              +-----------+-----------+
            api-a       api-b       api-c        three warehouseapi instances,
              |           |           |          one span per OTLP export
              +-----------+-----------+
                          |
                 nginx (round robin, no trace affinity)
              +-----------+-----------+
         collector-1  collector-2  collector-3  --- redis (shared keep decisions)
              |           |           |
              +-- every span -------------------> jaeger-truth   (ground truth)
              +-- distributed_tail_sampling ----> jaeger-sampled (always; verify.py reads it)
                                                  + Grafana Cloud Tempo (BACKEND=cloud)
              +-- own metrics, labelled collector / harness_run / harness_mode
                                                --> Grafana Cloud Mimir (BACKEND=cloud)
```

Because each span is exported on its own and nginx rotates across the
collectors, the spans of almost every trace land on several collectors. A kept
trace is only complete if every one of them reached the same decision.

## Setup

1. Build the collector image from the fork (needs Go on the host):
   `collector/build.sh` (set `FORK_DIR` if the fork lives elsewhere).
2. For Grafana Cloud: `cp .env.example .env`, set `BACKEND=cloud`, the OTLP
   endpoint and instance ID, and create `secrets/grafana_cloud_otlp_token`
   ([secrets/README.md](secrets/README.md)). Without them, `BACKEND=local`
   (the default) keeps everything on this machine.
3. The warehouseapi checkout must be at `../../warehouseapi`, on a branch with
   `API_FAULT_INJECTION` (`internal/server/faults.go`).

## Running

```
./run.sh base                  # error + latency policies, no baseline
./run.sh probabilistic         # plus a 10% probabilistic policy
./run.sh redis-down            # Redis stops for the middle third of the run
REDIS_UNAVAILABLE_BEHAVIOR=probabilistic_only ./run.sh redis-down
./run.sh rate-limit            # 5 keeps/s across the fleet, with an error storm
./run.sh baseline              # two-tier load_balancing + tail_sampling
./run.sh baseline-probabilistic
```

Each run writes `results/<scenario>-<timestamp>/`: `k6.json` (every trace and
its fault), `verify.json` (the checks), `resources.json` (collector CPU and
memory, Redis ops/s, decision latency) and the raw samples. `run.sh` exits
non-zero if a check fails. Settings: `DURATION_S` (120), `RATE` (20 req/s),
`DECISION_WAIT` (10s), `PROB_PCT` (10), `KEEP=1` to leave the stack up.

UIs while a run is up (`KEEP=1`): ground truth at http://localhost:16686, locally
sampled spans at http://localhost:16687, collector metrics at
http://localhost:1888{1,2,3}/metrics.

## Dashboard

With `BACKEND=cloud`, watch runs on the **Distributed Tail Sampling Harness**
dashboard (Grafana Cloud, folder *Distributed Tail Sampling*,
https://vibrantraccoon1385.grafana.net/d/dts-harness). Pick the run, mode and
collectors at the top. It shows decisions by source, policy and trigger, keep
writes, Redis latency and errors, decisions made without Redis, buffering, and
CPU, memory and span throughput per collector for both setups, plus the kept
traces in Tempo.

## What verify.py checks

| Check | How |
| --- | --- |
| Completeness | Every kept trace has exactly the spans jaeger-truth has (none missing on any collector) |
| Error capture | Every trace k6 sent with `X-Fault: error` is kept (subject to the rate limit) |
| Latency capture | Every trace with `X-Fault: latency=1500ms` is kept (`latency` policy: 1000ms per span) |
| Late keep | Covered by completeness: the error is on the SERVER span, which ends last, after its database spans were already exported to other collectors |
| No baseline by default | With `POLICIES=base`, no healthy trace is kept |
| Baseline rate and agreement | With `probabilistic`, the kept share is within 4σ of `PROB_PCT`, and the kept set is exactly the one tail_sampling's FNV hash selects |
| Redis down | Collectors stay up and `decisions_redis_unavailable` increments; under `probabilistic_only` traces stay complete |
| Rate limit | Keeps per second, across all collectors, stay within the limit (2x slack for window boundaries) |

The verifier reads kept traces from jaeger-sampled. With `BACKEND=cloud` the
collectors send the same sampled spans to both Tempo and jaeger-sampled, so no
Grafana read token is needed. `verify.py verify --backend cloud` can still read
Tempo directly, through Grafana's data source proxy with a read-only service
account token (`secrets/grafana_sa_token`).
