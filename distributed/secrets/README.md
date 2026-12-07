# Local secrets

Files here are gitignored (except this README). They never go in
`compose.yml`, `.env` or an image.

| File | What it is | Needed for |
| --- | --- | --- |
| `grafana_cloud_otlp_token` | Grafana Cloud access policy token with `traces:write` and `metrics:write` | `BACKEND=cloud`: the collectors' OTLP export, mounted as a Docker secret |
| `grafana_sa_token` | Grafana service account token with Viewer access (read only) | Optional: `verify.py verify --backend cloud`, to check traces in Tempo itself instead of jaeger-sampled |

Create a token in the Grafana Cloud portal (Access Policies, or a service
account for the read token), then write it without a trailing newline and
keep it private:

```
pbpaste | tr -d '\n' > secrets/grafana_cloud_otlp_token
chmod 600 secrets/grafana_cloud_otlp_token
```

Compose needs `grafana_cloud_otlp_token` to exist even for `BACKEND=local`
runs; `run.sh` creates an empty one if it is missing.
