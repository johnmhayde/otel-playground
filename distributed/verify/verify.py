#!/usr/bin/env python3
"""Checks a harness run against the Phase 7.4 assertions.

Ground truth comes from three places:
  * k6's JSON output (--out json): every trace the run started, with the fault
    k6 asked for (none, error, latency) and the tenant.
  * jaeger-truth: every span of every trace, captured before sampling.
  * the sampled backend: jaeger-sampled (BACKEND=local) or Grafana Cloud Tempo
    through Grafana's data source proxy (BACKEND=cloud).

A trace is "kept" if the backend has it and "complete" if the backend has
exactly the spans the truth has. Results go to stdout and --out as JSON.

Subcommands:
  verify   check a finished run (default)
  probe    measure end-to-end decision latency while a run is in progress

Standard library only.
"""

import argparse
import base64
import collections
import concurrent.futures
import fractions
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request

MAX_UINT64 = (1 << 64) - 1
DEFAULT_HASH_SALT = "default-hash-seed"


# --- backends ---------------------------------------------------------------


def http_json(url, headers=None, timeout=15):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


class Jaeger:
    """Reads traces from a Jaeger query API (all-in-one, v1 API)."""

    def __init__(self, base):
        self.base = base.rstrip("/")

    def span_ids(self, trace_id):
        """Returns {span ID: harness.collector} or None if the trace is absent."""
        doc = http_json(f"{self.base}/api/traces/{trace_id}")
        if not doc or not doc.get("data"):
            return None
        out = {}
        for t in doc["data"]:
            for s in t["spans"]:
                tags = t["processes"].get(s["processID"], {}).get("tags", [])
                out[s["spanID"]] = next((x["value"] for x in tags if x["key"] == "harness.collector"), "")
        return out


class GrafanaTempo:
    """Reads traces from Tempo through Grafana's data source proxy, with a
    read-only service account token (the same access the Grafana MCP uses)."""

    def __init__(self, grafana_url, datasource_uid, token):
        self.base = f"{grafana_url.rstrip('/')}/api/datasources/proxy/uid/{datasource_uid}"
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def span_ids(self, trace_id):
        doc = http_json(f"{self.base}/api/traces/{trace_id}", self.headers)
        if not doc:
            return None
        # Tempo returns OTLP JSON: {"batches": [...]} or {"resourceSpans": [...]};
        # span IDs are base64.
        batches = doc.get("batches") or doc.get("resourceSpans") or doc.get("trace", {}).get("resourceSpans") or []
        ids = {}
        for rs in batches:
            collector = ""
            for a in rs.get("resource", {}).get("attributes", []):
                if a.get("key") == "harness.collector":
                    collector = a.get("value", {}).get("stringValue", "")
            for ss in rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []:
                for s in ss.get("spans", []):
                    ids[base64.b64decode(s["spanId"]).hex()] = collector
        return ids or None


def sampled_backend(args):
    if args.backend == "local":
        return Jaeger(args.sampled_url)
    token_file = args.grafana_token_file
    with open(token_file) as f:
        token = f.read().strip()
    if not args.grafana_url:
        sys.exit("GRAFANA_URL is required with --backend cloud")
    return GrafanaTempo(args.grafana_url, args.tempo_uid, token)


# --- probabilistic policy, as tail_sampling computes it -----------------------


def fnv1a64(data):
    h = 0xCBF29CE484222325
    for b in data:
        h ^= b
        h = (h * 0x100000001B3) & MAX_UINT64
    return h


def go_threshold(ratio):
    """calculateThreshold from tail_sampling: MaxUint64 * ratio computed with
    Go's big.Float at 64-bit precision (round half to even), then truncated.
    Plain float math is off by one for most ratios."""
    exact = fractions.Fraction(MAX_UINT64) * fractions.Fraction(ratio)
    if exact <= 0:
        return 0
    # Normalize to m * 2**e with 2**63 <= m < 2**64, rounding m half to even.
    e = exact.numerator.bit_length() - exact.denominator.bit_length() - 63
    while exact / fractions.Fraction(2) ** e >= 1 << 64:
        e += 1
    while exact / fractions.Fraction(2) ** e < 1 << 63:
        e -= 1
    m = round(exact / fractions.Fraction(2) ** e)  # Python rounds half to even
    value = fractions.Fraction(m) * fractions.Fraction(2) ** e
    return min(MAX_UINT64, int(value))


def probabilistic_keeps(trace_id_hex, pct, salt=DEFAULT_HASH_SALT):
    """True if tail_sampling's (and distributed_tail_sampling's) probabilistic
    policy keeps the trace: FNV-1a(salt + trace ID) <= threshold."""
    return fnv1a64(salt.encode() + bytes.fromhex(trace_id_hex)) <= go_threshold(pct / 100)


# --- k6 output ---------------------------------------------------------------


def load_k6(path):
    """Returns {trace_id: {fault, tenant, status, time}} from k6 JSON output."""
    traces = {}
    with open(path) as f:
        for line in f:
            rec = json.loads(line)
            if rec.get("type") != "Point" or rec.get("metric") != "http_reqs":
                continue
            tags = rec["data"].get("tags", {})
            tid = tags.get("trace_id")
            if not tid:
                continue
            traces[tid] = {
                "fault": tags.get("fault", "none"),
                "tenant": tags.get("tenant", ""),
                "status": tags.get("status", ""),
                "time": rec["data"]["time"],
            }
    return traces


# --- collector metrics -------------------------------------------------------


def scrape(url):
    """Sums Prometheus text-format samples by metric name (labels ignored)."""
    totals = collections.Counter()
    with urllib.request.urlopen(url, timeout=10) as resp:
        for line in resp.read().decode().splitlines():
            if not line or line.startswith("#"):
                continue
            name_labels, _, value = line.rpartition(" ")
            name = name_labels.split("{", 1)[0]
            try:
                totals[name] += float(value)
            except ValueError:
                pass
    return totals


# --- verify ------------------------------------------------------------------


def fetch_all(traces, truth, sampled, concurrency):
    def one(tid):
        return tid, truth.span_ids(tid), sampled.span_ids(tid)

    out = {}
    with concurrent.futures.ThreadPoolExecutor(concurrency) as pool:
        for tid, t, s in pool.map(one, list(traces)):
            out[tid] = (t, s)
    return out


def check(name, ok, detail):
    return {"check": name, "pass": bool(ok), "detail": detail}


def verify(args):
    traces = load_k6(args.k6)
    if not traces:
        sys.exit(f"no traced requests in {args.k6}")
    print(f"{len(traces)} traces in {args.k6}; fetching truth and sampled spans...", file=sys.stderr)
    spans = fetch_all(traces, Jaeger(args.truth_url), sampled_backend(args), args.concurrency)

    by_fault = collections.defaultdict(lambda: {"sent": 0, "kept": 0, "complete": 0, "partial": 0, "no_truth": 0})
    partial_examples = []
    kept_ids = set()
    multi_span_kept, scattered = 0, 0
    for tid, info in traces.items():
        truth_ids, sampled_ids = spans[tid]
        row = by_fault[info["fault"]]
        row["sent"] += 1
        if not truth_ids:
            row["no_truth"] += 1
            continue
        if sampled_ids:
            row["kept"] += 1
            kept_ids.add(tid)
            if len(sampled_ids) > 1:
                multi_span_kept += 1
                scattered += len(set(sampled_ids.values())) > 1
            if set(sampled_ids) == set(truth_ids):
                row["complete"] += 1
            else:
                row["partial"] += 1
                if len(partial_examples) < 10:
                    partial_examples.append({
                        "trace_id": tid, "fault": info["fault"],
                        "truth_spans": len(truth_ids), "sampled_spans": len(sampled_ids),
                    })

    results = []
    total_partial = sum(r["partial"] for r in by_fault.values())
    total_kept = sum(r["kept"] for r in by_fault.values())
    partial_allowed = args.redis_down and args.behavior == "keep_local"
    results.append(check(
        "completeness: no partial traces",
        total_partial == 0 or partial_allowed,
        {"kept": total_kept, "partial": total_partial, "examples": partial_examples,
         "note": "partial traces are expected under keep_local while Redis is down" if partial_allowed else ""},
    ))

    # Only meaningful if spans of a trace really reached several collectors.
    # The baseline routes by trace ID, so its traces are never scattered.
    if args.mode == "distributed" and multi_span_kept:
        share = scattered / multi_span_kept
        results.append(check("scatter: kept traces were spread over several collectors", share >= 0.5,
                             {"multi_span_kept": multi_span_kept, "on_2_or_more_collectors": scattered,
                              "share": round(share, 4)}))

    rate_limited = args.rate_limit > 0
    for fault, label in (("error", "error capture"), ("latency", "latency capture")):
        r = by_fault.get(fault)
        if not r or r["sent"] == 0:
            continue
        measurable = r["sent"] - r["no_truth"]
        share = r["kept"] / measurable if measurable else 0.0
        if rate_limited or args.redis_down:
            ok = True  # judged by the rate-limit / Redis-down checks instead
        else:
            ok = r["kept"] == measurable
        results.append(check(f"{label}: every {fault} trace kept", ok,
                             {**r, "kept_share": round(share, 4), "judged_elsewhere": rate_limited or args.redis_down}))

    healthy = by_fault.get("none", {"sent": 0, "kept": 0, "no_truth": 0})
    healthy_ids = [tid for tid, i in traces.items() if i["fault"] == "none" and spans[tid][0]]
    if args.policies == "base":
        results.append(check("no baseline by default: no healthy trace kept",
                             healthy["kept"] == 0, healthy))
    else:
        expected = {tid for tid in healthy_ids if probabilistic_keeps(tid, args.prob_pct)}
        got = {tid for tid in healthy_ids if tid in kept_ids}
        share = len(got) / len(healthy_ids) if healthy_ids else 0.0
        # Binomial tolerance: 4 standard deviations, at least 1 point.
        n, p = len(healthy_ids), args.prob_pct / 100
        tol = max(0.01, 4 * ((p * (1 - p) / n) ** 0.5)) if n else 0.0
        results.append(check(
            "baseline rate: kept share of healthy traces matches sampling_percentage",
            abs(share - p) <= tol,
            {"healthy": n, "kept": len(got), "share": round(share, 4), "want": p, "tolerance": round(tol, 4)},
        ))
        unexpected, missing = got - expected, expected - got
        results.append(check(
            "baseline agreement: exactly the traces tail_sampling's hash selects",
            not unexpected and not missing,
            {"expected": len(expected), "unexpected": len(unexpected), "missing": len(missing),
             "examples": sorted(unexpected | missing)[:5]},
        ))

    if rate_limited:
        results.append(check_rate_limit(traces, spans, kept_ids, args))

    if args.metrics_urls:
        results.append(check_metrics(args))

    report = {
        "run": os.path.basename(args.k6),
        "settings": {k: v for k, v in vars(args).items() if k not in ("func", "grafana_token_file")},
        "by_fault": by_fault,
        "checks": results,
        "pass": all(c["pass"] for c in results),
    }
    text = json.dumps(report, indent=2, default=dict)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text + "\n")
    print(text)
    for c in results:
        print(f"{'PASS' if c['pass'] else 'FAIL'}  {c['check']}", file=sys.stderr)
    return 0 if report["pass"] else 1


def check_rate_limit(traces, spans, kept_ids, args):
    """Keep policies may keep at most rate_limit traces per tenant per second.
    Requests are grouped by the second k6 sent them, which approximates the
    collectors' windows; one second of slack per tenant-second absorbs
    boundary effects."""
    buckets = collections.defaultdict(lambda: {"sent": 0, "kept": 0})
    for tid, info in traces.items():
        if info["fault"] == "none" or not spans[tid][0]:
            continue
        sec = info["time"][:19]  # RFC3339 to the second
        b = buckets[(info["tenant"], sec)]
        b["sent"] += 1
        b["kept"] += tid in kept_ids
    limit = args.rate_limit
    over = [{"tenant": k[0], "second": k[1], **v} for k, v in buckets.items() if v["kept"] > 2 * limit]
    total_cap = sum(min(v["sent"], 2 * limit) for v in buckets.values())
    kept = sum(v["kept"] for v in buckets.values())
    sent = sum(v["sent"] for v in buckets.values())
    under_limit_seconds = [v for v in buckets.values() if v["sent"] <= limit]
    under_kept = sum(v["kept"] for v in under_limit_seconds)
    under_sent = sum(v["sent"] for v in under_limit_seconds)
    ok = not over and kept <= total_cap and (under_sent == 0 or under_kept / under_sent >= 0.95)
    return check("rate limit: error storm capped", ok, {
        "limit_per_tenant_second": limit, "keep_worthy_sent": sent, "kept": kept,
        "tenant_seconds_over_2x_limit": over[:5],
        "capture_in_seconds_under_limit": round(under_kept / under_sent, 4) if under_sent else None,
    })


def check_metrics(args):
    # The collector's Prometheus exporter may or may not add _total.
    prefix = "otelcol_processor_distributed_tail_sampling_"
    names = {
        "unavailable": prefix + "decisions_redis_unavailable",
        "redis_errors": prefix + "redis_errors",
        "decisions": prefix + "decisions",
    }
    per = {}
    up = True
    for url in args.metrics_urls.split(","):
        try:
            m = scrape(url)
            per[url] = {k: m.get(v, 0) + m.get(v + "_total", 0) for k, v in names.items()}
        except OSError as e:
            up = False
            per[url] = {"error": str(e)}
    unavailable = sum(v.get("unavailable", 0) for v in per.values())
    if args.redis_down:
        ok = up and unavailable > 0
        name = "redis down: collectors survived and counted decisions without Redis"
    else:
        ok = up
        name = "collectors up and reporting metrics"
    return check(name, ok, {"collectors": per, "decisions_redis_unavailable": unavailable})


# --- probe -------------------------------------------------------------------


def probe(args):
    """Every --interval seconds, sends one failing request with a known trace
    ID to --api and times how long until the sampled backend has the trace.
    Writes one JSON line per probe to --out."""
    sampled = sampled_backend(args)
    deadline = time.time() + args.duration
    with open(args.out, "a") as out:
        while time.time() < deadline:
            tid = secrets.token_hex(16)
            req = urllib.request.Request(f"{args.api.rstrip('/')}/api/v1/products?limit=1", headers={
                "traceparent": f"00-{tid}-{secrets.token_hex(8)}-01", "X-Fault": "error"})
            sent = time.time()
            try:
                urllib.request.urlopen(req, timeout=10)
            except urllib.error.HTTPError:
                pass  # the injected 500
            latency = None
            while time.time() - sent < args.timeout:
                if sampled.span_ids(tid):
                    latency = round(time.time() - sent, 2)
                    break
                time.sleep(1)
            out.write(json.dumps({"trace_id": tid, "sent": sent, "latency_s": latency}) + "\n")
            out.flush()
            time.sleep(max(0, args.interval - (time.time() - sent)))


def main():
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")

    def common(sp):
        sp.add_argument("--backend", default=env("BACKEND", "local"), choices=["local", "cloud"])
        sp.add_argument("--sampled-url", default="http://localhost:16687")
        sp.add_argument("--grafana-url", default=env("GRAFANA_URL"))
        sp.add_argument("--tempo-uid", default=env("GRAFANA_TEMPO_UID", "grafanacloud-traces"))
        sp.add_argument("--grafana-token-file", default="secrets/grafana_sa_token")

    v = sub.add_parser("verify")
    common(v)
    v.add_argument("--k6", required=True, help="k6 --out json file")
    v.add_argument("--truth-url", default="http://localhost:16686")
    v.add_argument("--mode", default="distributed", choices=["distributed", "baseline"])
    v.add_argument("--policies", default="base", choices=["base", "probabilistic"])
    v.add_argument("--prob-pct", type=float, default=10)
    v.add_argument("--rate-limit", type=int, default=0)
    v.add_argument("--redis-down", action="store_true")
    v.add_argument("--behavior", default="keep_local", choices=["keep_local", "probabilistic_only"])
    v.add_argument("--metrics-urls", default="", help="comma-separated collector /metrics URLs")
    v.add_argument("--concurrency", type=int, default=16)
    v.add_argument("--out")
    v.set_defaults(func=verify)

    pr = sub.add_parser("probe")
    common(pr)
    pr.add_argument("--api", default="http://localhost:18080")
    pr.add_argument("--duration", type=float, required=True)
    pr.add_argument("--interval", type=float, default=10)
    pr.add_argument("--timeout", type=float, default=120)
    pr.add_argument("--out", required=True)
    pr.set_defaults(func=probe)

    args = p.parse_args()
    if not args.cmd:
        p.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
