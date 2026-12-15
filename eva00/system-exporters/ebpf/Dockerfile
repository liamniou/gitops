# ebpf_exporter with the process-io program baked in (upstream's recommended
# way to ship custom programs). amd64 only (-D__TARGET_ARCH_x86).
FROM debian:bookworm-slim AS build

ARG EBPF_EXPORTER_REF=v2.5.1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates clang git libbpf-dev \
    && rm -rf /var/lib/apt/lists/*

# Only for the CO-RE vmlinux.h and examples/maps.bpf.h helpers.
RUN git clone --depth 1 --branch "${EBPF_EXPORTER_REF}" https://github.com/cloudflare/ebpf_exporter /src

COPY process-io.bpf.c /src/examples/
RUN clang -mcpu=v3 -g -O2 -Wall -Werror -D__TARGET_ARCH_x86 \
        -I/src/include/x86 -I/src/examples \
        -target bpf -c /src/examples/process-io.bpf.c -o /process-io.bpf.o

FROM ghcr.io/cloudflare/ebpf_exporter:v2.5.1

COPY --from=build /process-io.bpf.o /config/
COPY process-io.yaml /config/

CMD ["--config.dir=/config", "--config.names=process-io"]
