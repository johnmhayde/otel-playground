# The binary is built on the host by build.sh, from the local fork.
FROM gcr.io/distroless/static-debian12
COPY build/otelcol-dts /otelcol-dts
COPY build/FORK_COMMIT /FORK_COMMIT
ENTRYPOINT ["/otelcol-dts"]
