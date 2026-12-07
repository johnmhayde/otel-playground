#!/usr/bin/env bash
# Builds the otelcol-dts binary for the harness image from the local fork of
# opentelemetry-collector-contrib, then the image itself.
#
#   FORK_DIR  the fork checkout (default ../../../distributedtailsamplingprocessor)
#   GOARCH    target architecture (default: this machine's)
#
# Needs Go on the host. The fork's own builder (internal/tools) is used, so
# the builder and the components are always the same version.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
fork=$(cd "${FORK_DIR:-$here/../../../distributedtailsamplingprocessor}" && pwd)
out="$here/build"
src="$out/src"
arch="${GOARCH:-$(go env GOARCH)}"

rm -rf "$src"
mkdir -p "$src"

# The builder config with an absolute output path and a replace for every
# module in the fork (what the fork's ocb-add-replaces.sh does).
config="$out/builder-config-replaced.yaml"
sed "s#OUTPUT_PATH#$src#" "$here/builder-config.yaml" > "$config"
echo "replaces:" >> "$config"
(cd "$fork" && find . -type f -name go.mod -not -path './cmd/otelcontribcol/*' -not -path './cmd/oteltestbedcol/*' -exec dirname {} \; | sort) |
  while read -r mod_path; do
    mod=${mod_path#.}
    echo "  - github.com/open-telemetry/opentelemetry-collector-contrib$mod => $fork$mod" >> "$config"
  done

# Seed go.sum from the fork, as `make genotelcontribcol` does.
(cd "$fork" && git ls-files -z '*go.sum' | xargs -0 cat | sort -u) > "$src/go.sum"

builder=$(cd "$fork" && GOOS= GOARCH= go tool -modfile=internal/tools/go.mod -n go.opentelemetry.io/collector/cmd/builder)
"$builder" --skip-compilation --config "$config"

(cd "$src" && CGO_ENABLED=0 GOOS=linux GOARCH="$arch" go build -trimpath -o "$out/otelcol-dts" .)
git -C "$fork" rev-parse --short HEAD > "$out/FORK_COMMIT"
echo "built $out/otelcol-dts (linux/$arch) from fork $(cat "$out/FORK_COMMIT")"

docker build -t otel-playground/otelcol-dts:latest "$here"
