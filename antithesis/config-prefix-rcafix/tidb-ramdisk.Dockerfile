# syntax=docker/dockerfile:1
# Same build as antithesis/tidb/Dockerfile (pinned ref, PATCH_SET patches applied with git apply,
# Antithesis-instrumented tidb-server + br), but the clone, Go module cache, Go build cache and
# temp dirs live on tmpfs mounts so the build needs almost no disk (the host disk was ~1-3 GB free).
# Built for the recovered-table-crashes-every-tidb repro:
#   docker build -f antithesis/config-prefix-rcafix/tidb-ramdisk.Dockerfile antithesis/ \
#     --build-arg SUT_REF=f43a13324440f92209e2a9f04c0bbe9cf763978d \
#     --build-arg TOOLCHAIN_IMAGE=golang:1.24.13-bookworm --build-arg PATCH_SET=rcafix \
#     -t linkedin-tidb-tidb:f43a1332-rcafix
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
COPY patches/ /patches/
ENV GOTOOLCHAIN=local CGO_ENABLED=1 GOMODCACHE=/ram/gomod GOCACHE=/ram/gocache TMPDIR=/ram/tmp
RUN --mount=type=tmpfs,target=/src --mount=type=tmpfs,target=/ram \
    set -e; mkdir -p /ram/gomod /ram/gocache /ram/tmp /out; \
    git clone --filter=blob:none "${SUT_REPO}" /src && git -C /src checkout --detach "${SUT_REF}"; \
    if ls /patches/${PATCH_SET}/*.patch >/dev/null 2>&1; then \
      for p in /patches/${PATCH_SET}/*.patch; do echo "applying $p"; git -C /src apply --whitespace=nowarn "$p"; done; \
    fi; \
    cd /src; git status --short; \
    echo "$(git describe --tags --always)" > /out/.release-version; git rev-parse HEAD > /out/.git-hash; \
    cat /out/.release-version /out/.git-hash; go version; \
    go install github.com/antithesishq/antithesis-sdk-go/tools/antithesis-go-toolexec@${ANTITHESIS_SDK_GO_VERSION}; \
    go get github.com/antithesishq/antithesis-sdk-go@${ANTITHESIS_SDK_GO_VERSION}; \
    LDFLAGS="-X 'github.com/pingcap/tidb/pkg/parser/mysql.TiDBReleaseVersion=$(cat /out/.release-version)' \
      -X 'github.com/pingcap/tidb/pkg/util/versioninfo.TiDBBuildTS=$(date -u '+%Y-%m-%d %H:%M:%S')' \
      -X 'github.com/pingcap/tidb/pkg/util/versioninfo.TiDBGitHash=$(cat /out/.git-hash)' \
      -X 'github.com/pingcap/tidb/pkg/util/versioninfo.TiDBGitBranch=HEAD' \
      -X 'github.com/pingcap/tidb/pkg/util/versioninfo.TiDBEdition=Community'"; \
    export GOFLAGS="-mod=mod -toolexec=antithesis-go-toolexec -tags=codes"; \
    go build -ldflags "$LDFLAGS" -o /out/tidb-server ./cmd/tidb-server; \
    go build -ldflags "$LDFLAGS" -o /out/br ./br/cmd/br; \
    rm -f /out/.release-version /out/.git-hash; \
    for b in tidb-server br; do \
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
