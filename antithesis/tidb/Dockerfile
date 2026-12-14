# syntax=docker/dockerfile:1
# speedrun: pinned-ref TiDB image (tidb-server + br), Antithesis coverage-instrumented.
# One Dockerfile builds any ref; only build args change.
# Build context: antithesis/   e.g.
#   docker build -f antithesis/tidb/Dockerfile antithesis/ \
#     --build-arg SUT_REF=<sha> [--build-arg TOOLCHAIN_IMAGE=<golang image>]
#
# Toolchain per ref:
#   v8.5.8 8b857efa (current, default): golang:1.25.12-bookworm (go.mod: go 1.25.12)
#   v8.5.2 f43a1332 (prefix):           golang:1.24.13-bookworm (go.mod says go 1.23.6, but the
#     Antithesis Go SDK / antithesis-go-toolexec need Go >= 1.24, so 1.24 is the closest usable)
#
# Instrumentation (plugin references/workload/languages/go.md + snouty
# /docs/reference/sdk/go/instrumentation/): the Go SDK is added to the module with `go get`, and
# both binaries are built with -toolexec=antithesis-go-toolexec and CGO_ENABLED=1. The toolexec
# writes the symbol tables to /symbols, which the runtime image carries.
ARG TOOLCHAIN_IMAGE=golang:1.25.12-bookworm
ARG RUNTIME_IMAGE=debian:bookworm-slim
ARG SUT_REPO=https://github.com/pingcap/tidb
ARG SUT_REF=8b857efa20363d50a8fa2ea7dd9809a85a61b115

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
# Version strings come from the pinned commit, before the build edits go.mod.
RUN set -e; mkdir -p /out; \
    echo "$(git describe --tags --always)" > /out/.release-version; git rev-parse HEAD > /out/.git-hash; \
    cat /out/.release-version /out/.git-hash; go version

RUN --mount=type=cache,id=go-mod,target=/go/pkg/mod \
    set -e; \
    go install github.com/antithesishq/antithesis-sdk-go/tools/antithesis-go-toolexec@${ANTITHESIS_SDK_GO_VERSION}; \
    go get github.com/antithesishq/antithesis-sdk-go@${ANTITHESIS_SDK_GO_VERSION}; \
    git diff --stat; \
    LDFLAGS="-X 'github.com/pingcap/tidb/pkg/parser/mysql.TiDBReleaseVersion=$(cat /out/.release-version)' \
      -X 'github.com/pingcap/tidb/pkg/util/versioninfo.TiDBBuildTS=$(date -u '+%Y-%m-%d %H:%M:%S')' \
      -X 'github.com/pingcap/tidb/pkg/util/versioninfo.TiDBGitHash=$(cat /out/.git-hash)' \
      -X 'github.com/pingcap/tidb/pkg/util/versioninfo.TiDBGitBranch=HEAD' \
      -X 'github.com/pingcap/tidb/pkg/util/versioninfo.TiDBEdition=Community'"; \
    # -mod=mod: on older refs `go get` of the SDK bumps golang.org/x/* (SDK needs x/tools v0.42),
    # whose go.sum entries the ref doesn't have; let the build record them.
    export GOFLAGS="-mod=mod -toolexec=antithesis-go-toolexec -tags=codes"; \
    go build -ldflags "$LDFLAGS" -o /out/tidb-server ./cmd/tidb-server; \
    go build -ldflags "$LDFLAGS" -o /out/br ./br/cmd/br; \
    rm -f /out/.release-version /out/.git-hash

# Instrumentation check (go.md): each binary has the coverage init symbol; symbol tables exist.
RUN set -e; for b in tidb-server br; do \
      n=$(go tool nm /out/$b | grep -c 'voidstarHandler).init_coverage'); echo "$b init_coverage symbols: $n"; [ "$n" -gt 0 ]; \
    done; echo "symbol tables in /symbols: $(ls /symbols | wc -l)"; [ "$(ls /symbols | wc -l)" -gt 0 ]; \
    /out/tidb-server -V

FROM ${RUNTIME_IMAGE}
ARG SUT_REF
RUN apt-get update && apt-get install -y --no-install-recommends \
      nfs-common fuse3 procps curl ca-certificates iproute2 \
 && rm -rf /var/lib/apt/lists/*
ENV NO_COLOR=1 SPEEDRUN_SUT_REF=${SUT_REF}
COPY --from=build /out/tidb-server /out/br /usr/local/bin/
COPY --from=build /symbols/ /symbols/
EXPOSE 4000 10080
CMD ["/usr/local/bin/tidb-server"]
