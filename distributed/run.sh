#!/usr/bin/env bash
# Runs one harness scenario end to end and verifies it:
#   up -> seed -> k6 (with resource sampling and a latency probe) -> wait for
#   the last decisions -> verify.py -> resource summary -> down.
#
#   ./run.sh <scenario>
#
# Scenarios:
#   base           distributed, error + latency policies only (no baseline)
#   probabilistic  distributed, plus a PROB_PCT% probabilistic policy
#   redis-down     probabilistic; Redis stops for the middle third of the run
#                  (REDIS_UNAVAILABLE_BEHAVIOR: keep_local or probabilistic_only)
#   rate-limit     base, with RATE_LIMIT=5/s across the fleet and an error storm
#   baseline       two-tier load_balancing + tail_sampling, base policies
#   baseline-probabilistic   the same with the probabilistic policy
#
# Settings (environment or .env): BACKEND, DURATION_S (120), RATE (20),
# DECISION_WAIT (10s), PROB_PCT (10), REDIS_UNAVAILABLE_BEHAVIOR, KEEP=1 to
# leave the stack running afterwards.
set -euo pipefail
cd "$(dirname "$0")"
# .env supplies defaults; variables already set in the environment win.
if [ -f .env ]; then
  while IFS='=' read -r key value; do
    case "$key" in ''|\#*) continue ;; esac
    [ -z "${!key+x}" ] && export "$key=$value"
  done < .env
fi

scenario=${1:?usage: run.sh <scenario>}
export BACKEND=${BACKEND:-local}
export DURATION_S=${DURATION_S:-120} RATE=${RATE:-20}
export DECISION_WAIT=${DECISION_WAIT:-10s} PROB_PCT=${PROB_PCT:-10}
export REDIS_UNAVAILABLE_BEHAVIOR=${REDIS_UNAVAILABLE_BEHAVIOR:-keep_local}
export RATE_LIMIT=0 POLICIES=base
profile=distributed
burst=0
verify_args=()
case "$scenario" in
  base) ;;
  probabilistic) POLICIES=probabilistic ;;
  redis-down) POLICIES=probabilistic; verify_args+=(--redis-down --behavior "$REDIS_UNAVAILABLE_BEHAVIOR") ;;
  rate-limit) RATE_LIMIT=5; burst=60; verify_args+=(--rate-limit 5) ;;
  baseline) profile=baseline ;;
  baseline-probabilistic) profile=baseline; POLICIES=probabilistic ;;
  *) echo "unknown scenario: $scenario" >&2; exit 2 ;;
esac
export RUN_ID="${scenario}-$(date +%Y%m%d-%H%M%S)"
results="results/$RUN_ID"
mkdir -p "$results"
[ -f secrets/grafana_cloud_otlp_token ] || { touch secrets/grafana_cloud_otlp_token; chmod 600 secrets/grafana_cloud_otlp_token; }
if [ "$BACKEND" = cloud ] && [ ! -s secrets/grafana_cloud_otlp_token ]; then
  echo "BACKEND=cloud needs secrets/grafana_cloud_otlp_token (secrets/README.md)" >&2; exit 1
fi
# With BACKEND=cloud, sampled spans also go to jaeger-sampled, which
# verify.py checks (config/backend-cloud.yaml).
if [ "$BACKEND" = cloud ]; then
  export SAMPLED_EXPORTERS='[otlp_http/sampled, otlp_http/sampled_local]'
else
  export SAMPLED_EXPORTERS='[otlp_http/sampled]'
fi
compose() { docker compose --profile "$profile" "$@"; }

echo "== $RUN_ID: $profile, POLICIES=$POLICIES, BACKEND=$BACKEND, ${RATE}/s for ${DURATION_S}s"
compose down -v --remove-orphans >/dev/null 2>&1 || true
compose up -d --build --wait
compose run --rm seed >/dev/null

# Resource samples every 5s while k6 runs (docker stats, Redis INFO).
( while true; do
    docker stats --no-stream --format '{{json .}}' | sed "s/^/{\"t\":$(date +%s),\"s\":/; s/$/}/"
    sleep 5
  done ) > "$results/stats.jsonl" &
stats_pid=$!
redis_before=""
[ "$profile" = distributed ] && redis_before=$(compose exec -T redis redis-cli INFO stats | tr -d '\r' | grep -E '^total_commands_processed:' | cut -d: -f2)

python3 verify/verify.py probe --backend local --duration "$DURATION_S" --interval 10 \
  --out "$results/probe.jsonl" >"$results/probe.log" 2>&1 &
probe_pid=$!

if [ "$scenario" = redis-down ]; then
  ( sleep $((DURATION_S / 3)); echo "-- stopping redis"; compose stop redis >/dev/null
    sleep $((DURATION_S / 3)); echo "-- starting redis"; compose start redis >/dev/null ) &
fi

compose run --rm -e DURATION_S -e RATE -e BURST_RATE="$burst" k6 \
  run --quiet --out "json=/results/$RUN_ID/k6.json" /scripts/distributed-sampling.js | tail -25

# Last decisions: decision_wait + decision_grace + one tick, plus backend ingest.
sleep $(( ${DECISION_WAIT%s} + 2 + 1 + 15 ))
wait "$probe_pid" || true
redis_after=""
[ "$profile" = distributed ] && redis_after=$(compose exec -T redis redis-cli INFO stats | tr -d '\r' | grep -E '^total_commands_processed:' | cut -d: -f2)
kill "$stats_pid" 2>/dev/null || true

metrics=""
[ "$profile" = distributed ] && metrics="http://localhost:18881/metrics,http://localhost:18882/metrics,http://localhost:18883/metrics"
set +e
python3 verify/verify.py verify --backend local --k6 "$results/k6.json" --mode "$profile" \
  --policies "$POLICIES" --prob-pct "$PROB_PCT" --metrics-urls "$metrics" \
  ${verify_args[@]+"${verify_args[@]}"} --out "$results/verify.json" > /dev/null
verify_exit=$?
set -e

python3 - "$results" "${redis_before:-}" "${redis_after:-}" "$DURATION_S" <<'PY'
import json, statistics, sys, collections
results, before, after, duration = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
cpu, mem = collections.defaultdict(list), collections.defaultdict(list)
for line in open(f"{results}/stats.jsonl"):
    try:
        rec = json.loads(line)["s"]
    except (ValueError, KeyError):
        continue
    name = rec["Name"].replace("dts-harness-", "").rsplit("-", 1)[0]
    if not any(k in name for k in ("collector", "lb", "tail", "redis")):
        continue
    cpu[name].append(float(rec["CPUPerc"].rstrip("%")))
    used = rec["MemUsage"].split("/")[0].strip()
    unit = {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024}
    for u, f in unit.items():
        if used.endswith(u):
            mem[name].append(float(used[: -len(u)]) * f)
lat = [json.loads(l)["latency_s"] for l in open(f"{results}/probe.jsonl")] if __import__("os").path.exists(f"{results}/probe.jsonl") else []
seen = [x for x in lat if x is not None]
summary = {
    "containers": {n: {"cpu_pct_mean": round(statistics.mean(cpu[n]), 1), "cpu_pct_max": round(max(cpu[n]), 1),
                       "mem_mib_max": round(max(mem[n]), 1)} for n in sorted(cpu) if cpu[n] and mem[n]},
    "redis_ops_per_sec": round((int(after) - int(before)) / duration, 1) if before and after else None,
    "decision_latency_s": {"probes": len(lat), "seen": len(seen),
                           "p50": statistics.median(seen) if seen else None, "max": max(seen) if seen else None},
}
json.dump(summary, open(f"{results}/resources.json", "w"), indent=2)
print(json.dumps(summary, indent=2))
PY

echo "== checks"
python3 -c "import json,sys; [print(('PASS' if c['pass'] else 'FAIL'), ' ', c['check']) for c in json.load(open(sys.argv[1]))['checks']]" "$results/verify.json"
echo "results in $results"
[ "${KEEP:-0}" = 1 ] || compose down -v --remove-orphans >/dev/null
exit $verify_exit
