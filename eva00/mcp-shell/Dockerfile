# supergateway bridges mcp-shell (stdio-only) to Streamable HTTP, which is the
# only MCP transport Nod speaks.
FROM sonirico/mcp-shell:v1.1.1@sha256:61ccafd3316c5fce2c4ac2922bb5ee351844bcdd1152d64b130dad06b5a32f5c AS mcp-shell

FROM supercorp/supergateway:4.4.0@sha256:eff194bad4cf99ad1e5dff0de47ce526b2f1af0eaaf6a4033fa45033ca340e36

RUN apk add --no-cache \
      bash coreutils findutils grep sed gawk procps less \
      git openssh-client curl wget jq ca-certificates \
      tar gzip xz unzip python3 tzdata

COPY --from=mcp-shell /usr/local/bin/mcp-shell /usr/local/bin/mcp-shell
