# syntax=docker/dockerfile:1
# speedrun: pinned-ref PD image (pd-server), Antithesis coverage-instrumented.
# One Dockerfile builds any ref; only build args change.
# Build context: antithesis/   e.g.
#   docker build -f antithesis/pd/Dockerfile antithesis/ \
#     --build-arg SUT_REF=<sha> [--build-arg TOOLCHAIN_IMAGE=<golang image>]
#
# Toolchain per ref:
#   v8.5.8 4ecadf2f (current, default): golang:1.25.12-bookworm (go.mod: go 1.25.12)
#   v8.5.2 4cd009c4 (prefix):           golang:1.24.13-bookworm (go.mod says go 1.23, but the
#     Antithesis Go SDK / antithesis-go-toolexec need Go >= 1.24, so 1.24 is the closest usable)
#
# Built like `make pd-server-basic` (tag without_dashboard: no embedded dashboard UI, which needs
# a network download), plus CGO_ENABLED=1 and -toolexec=antithesis-go-toolexec per the plugin's
# references/workload/languages/go.md. The toolexec writes symbol tables to /symbols.
ARG TOOLCHAIN_IMAGE=golang:1.25.12-bookworm
ARG RUNTIME_IMAGE=debian:bookworm-slim
ARG SUT_REPO=https://github.com/tikv/pd
ARG SUT_REF=4ecadf2f59e4fa04fe0e611c6d7808e8b1806ce7

FROM ${TOOLCHAIN_IMAGE} AS build
ARG SUT_REPO
ARG SUT_REF
ARG PATCH_SET=common
ARG ANTITHESIS_SDK_GO_VERSION=v0.9.0
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates build-essential \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --filter=blob:none "${SUT_REPO}" /src && git -C /src checkout --detach "${SUT_REF}"
COPY patches/ /patches/
RUN set -e; if ls /patches/${PATCH_SET}/*.patch >/dev/null 2>&1; then \
      for p in /patches/${PATCH_SET}/*.patch; do echo "applying $p"; git -C /src apply --whitespace=nowarn "$p"; done; \
    fi
WORKDIR /src
ENV GOTOOLCHAIN=local CGO_ENABLED=1
RUN set -e; mkdir -p /out; \
    echo "$(git describe --tags --always)" > /out/.release-version; git rev-parse HEAD > /out/.git-hash; \
    cat /out/.release-version /out/.git-hash; go version

RUN --mount=type=cache,id=go-mod,target=/go/pkg/mod \
    set -e; \
    go install github.com/antithesishq/antithesis-sdk-go/tools/antithesis-go-toolexec@${ANTITHESIS_SDK_GO_VERSION}; \
    go get github.com/antithesishq/antithesis-sdk-go@${ANTITHESIS_SDK_GO_VERSION}; \
    git diff --stat; \
    LDFLAGS="-X 'github.com/tikv/pd/pkg/versioninfo.PDReleaseVersion=$(cat /out/.release-version)' \
      -X 'github.com/tikv/pd/pkg/versioninfo.PDBuildTS=$(date -u '+%Y-%m-%d %I:%M:%S')' \
      -X 'github.com/tikv/pd/pkg/versioninfo.PDGitHash=$(cat /out/.git-hash)' \
      -X 'github.com/tikv/pd/pkg/versioninfo.PDGitBranch=HEAD' \
      -X 'github.com/tikv/pd/pkg/versioninfo.PDEdition=Community'"; \
    export GOFLAGS="-toolexec=antithesis-go-toolexec -tags=without_dashboard"; \
    go build -ldflags "$LDFLAGS" -o /out/pd-server ./cmd/pd-server; \
    rm -f /out/.release-version /out/.git-hash

# Instrumentation check (go.md).
RUN set -e; n=$(go tool nm /out/pd-server | grep -c 'voidstarHandler).init_coverage'); \
    echo "pd-server init_coverage symbols: $n"; [ "$n" -gt 0 ]; \
    echo "symbol tables in /symbols: $(ls /symbols | wc -l)"; [ "$(ls /symbols | wc -l)" -gt 0 ]; \
    /out/pd-server -V

FROM ${RUNTIME_IMAGE}
ARG SUT_REF
RUN apt-get update && apt-get install -y --no-install-recommends \
      nfs-common fuse3 procps curl ca-certificates iproute2 \
 && rm -rf /var/lib/apt/lists/*
ENV NO_COLOR=1 SPEEDRUN_SUT_REF=${SUT_REF}
COPY --from=build /out/pd-server /usr/local/bin/
COPY --from=build /symbols/ /symbols/
EXPOSE 2379 2380
CMD ["/usr/local/bin/pd-server"]
