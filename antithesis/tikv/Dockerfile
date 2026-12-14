# syntax=docker/dockerfile:1
# speedrun: pinned-ref TiKV image (tikv-server + tikv-ctl), Antithesis coverage-instrumented.
# One Dockerfile builds any ref; only build args change.
# Build context: antithesis/   e.g.
#   docker build -f antithesis/tikv/Dockerfile antithesis/ \
#     --build-arg SUT_REF=<sha> [--build-arg RUST_TOOLCHAIN=<channel>]
#
# Toolchain per ref (RUST_TOOLCHAIN must equal the ref's rust-toolchain.toml channel; the build
# fails early if it doesn't):
#   v8.5.8 a1fdd6a5 (current, default): nightly-2026-01-30
#   v8.5.2 a150e456 (prefix):           nightly-2023-12-28
#
# Instrumentation (plugin references/workload/languages/rust.md + snouty
# /docs/reference/sdk/rust/instrumentation/): the antithesis-instrumentation crate is added to
# tikv-server and tikv-ctl and referenced once in each main.rs; the sancov rustflags are passed as
# --config options with build.target set and release debug info on. TiKV's release profile uses
# lto = "thin", which compile-time instrumentation doesn't survive, so this build sets lto = false
# (instead of link-time instrumentation, which needs an LLVM-matched lld the 2023 nightly lacks).
# jemalloc is kept, but WITHOUT the mem-profiling feature (no jemalloc profiling compiled in, so no
# prof:true init can deadlock against libvoidstar's constructor).
ARG TOOLCHAIN_IMAGE=rust:1-bookworm
ARG RUNTIME_IMAGE=debian:bookworm-slim
ARG SUT_REPO=https://github.com/tikv/tikv
ARG SUT_REF=a1fdd6a59bb9c8a282c15677e1894501a52425cf

FROM ${TOOLCHAIN_IMAGE} AS build
ARG SUT_REPO
ARG SUT_REF
ARG PATCH_SET=common
ARG RUST_TOOLCHAIN=nightly-2026-01-30
ARG ANTITHESIS_INSTRUMENTATION_VERSION=0.1.1
ARG CARGO_BUILD_JOBS=16
# Makefile's default ENABLE_FEATURES on Linux, minus mem-profiling (jemalloc profiling) and
# pprof-fp (needs -Zbuild-std).
ARG TIKV_FEATURES="memory-engine jemalloc portable sse test-engine-kv-rocksdb test-engine-raft-raft-engine trace-async-tasks openssl-vendored"

RUN apt-get update && apt-get install -y --no-install-recommends \
      git ca-certificates curl build-essential cmake perl python3 pkg-config unzip \
      clang libclang-dev protobuf-compiler golang-go binutils \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --filter=blob:none "${SUT_REPO}" /src && git -C /src checkout --detach "${SUT_REF}"
COPY patches/ /patches/
RUN set -e; if ls /patches/${PATCH_SET}/*.patch >/dev/null 2>&1; then \
      for p in /patches/${PATCH_SET}/*.patch; do echo "applying $p"; git -C /src apply --whitespace=nowarn "$p"; done; \
    fi
WORKDIR /src

# Toolchain: the ref's own rust-toolchain channel, checked against RUST_TOOLCHAIN.
# RUSTUP_TOOLCHAIN overrides the file so rustup doesn't try to install its extra components.
ENV RUSTUP_TOOLCHAIN=${RUST_TOOLCHAIN}
RUN set -e; want=$(sed -n 's/^channel *= *"\(.*\)"/\1/p' rust-toolchain.toml rust-toolchain 2>/dev/null | head -1); \
    echo "ref wants toolchain: ${want}; RUST_TOOLCHAIN=${RUST_TOOLCHAIN}"; \
    if [ -n "$want" ] && [ "$want" != "${RUST_TOOLCHAIN}" ]; then \
      echo "ERROR: pass --build-arg RUST_TOOLCHAIN=${want} for this ref" >&2; exit 1; fi; \
    rustup toolchain install "${RUST_TOOLCHAIN}" --profile minimal && rustc --version && cargo --version

# Antithesis instrumentation crate, as a path dependency of both binaries. The crate is edition
# 2024; for a toolchain older than Rust 1.85 (the prefix ref's 2023 nightly) the same crate is
# ported to edition 2021 syntax (the C shim that loads libvoidstar is unchanged).
RUN set -e; mkdir -p /opt/antithesis-instrumentation; \
    curl -fsSLA antithesis-skill "https://crates.io/api/v1/crates/antithesis-instrumentation/${ANTITHESIS_INSTRUMENTATION_VERSION}/download" \
      | tar xz --strip-components=1 -C /opt/antithesis-instrumentation; \
    minor=$(rustc --version | sed -E 's/^rustc 1\.([0-9]+).*/\1/'); \
    if [ "$minor" -lt 85 ]; then \
      echo "rustc 1.$minor < 1.85: porting antithesis-instrumentation to edition 2021"; \
      cd /opt/antithesis-instrumentation; \
      sed -i -e 's/^edition = "2024"/edition = "2021"/' -e '/^autolib *=/d' Cargo.toml; \
      sed -i 's/cargo::/cargo:/g' build.rs; \
      sed -i -e 's/^unsafe extern "C" {/extern "C" {/' \
             -e 's/#\[unsafe(link_section = "\.init_array")\]/#[link_section = ".init_array"]/' src/lib.rs; \
      cat src/lib.rs | tail -12; \
    fi
RUN --mount=type=cache,id=cargo-registry,target=/usr/local/cargo/registry \
    --mount=type=cache,id=cargo-git,target=/usr/local/cargo/git \
    set -e; \
    for c in tikv-server tikv-ctl; do \
      cargo add --manifest-path cmd/$c/Cargo.toml antithesis-instrumentation --path /opt/antithesis-instrumentation; \
      printf '\n// Antithesis coverage instrumentation runtime shim (speedrun build).\nuse antithesis_instrumentation as _;\n' >> cmd/$c/src/main.rs; \
    done; \
    git -C /src status --short

RUN --mount=type=cache,id=cargo-registry,target=/usr/local/cargo/registry \
    --mount=type=cache,id=cargo-git,target=/usr/local/cargo/git \
    --mount=type=cache,id=tikv-target-${SUT_REF},target=/src/target \
    set -e; \
    export TIKV_BUILD_GIT_HASH=$(git rev-parse HEAD) \
           TIKV_BUILD_GIT_TAG=$(git describe --tags --always 2>/dev/null || echo unknown) \
           TIKV_BUILD_GIT_BRANCH=HEAD \
           TIKV_ENABLE_FEATURES="${TIKV_FEATURES}" TIKV_PROFILE=release \
           CARGO_BUILD_JOBS=${CARGO_BUILD_JOBS} CARGO_BUILD_PIPELINING=true; \
    cargo build --release --no-default-features --features "${TIKV_FEATURES}" \
      --config 'build.target = "x86_64-unknown-linux-gnu"' \
      --config 'profile.release.debug = true' \
      --config 'profile.release.lto = false' \
      --config 'target.x86_64-unknown-linux-gnu.rustflags = ["-Ccodegen-units=1", "-Cpasses=sancov-module", "-Cllvm-args=-sanitizer-coverage-level=3", "-Cllvm-args=-sanitizer-coverage-trace-pc-guard", "-Cllvm-args=-sanitizer-coverage-pc-table", "-Clink-args=-Wl,--build-id"]'; \
    mkdir -p /out; \
    cp target/x86_64-unknown-linux-gnu/release/tikv-server target/x86_64-unknown-linux-gnu/release/tikv-ctl /out/

# Instrumentation check (rust.md): libvoidstar loader linked (T), sancov sections present,
# debug info present.
RUN set -e; for b in /out/tikv-server /out/tikv-ctl; do \
      echo "== $b"; \
      nm "$b" | grep -E ' T antithesis_load_libvoidstar$'; \
      readelf -S "$b" | grep -E '__sancov_guards'; \
      readelf -S "$b" | grep -E '__sancov_pcs'; \
      n=$(readelf -S "$b" | grep -c debug_info); echo "debug_info sections: $n"; [ "$n" -gt 0 ]; \
      readelf -n "$b" | grep -A1 'Build ID' | head -2; \
    done; /out/tikv-server -V

FROM ${RUNTIME_IMAGE}
ARG SUT_REF
RUN apt-get update && apt-get install -y --no-install-recommends \
      nfs-common fuse3 procps curl ca-certificates iproute2 \
 && rm -rf /var/lib/apt/lists/*
ENV NO_COLOR=1 SPEEDRUN_SUT_REF=${SUT_REF}
COPY --from=build /out/tikv-server /out/tikv-ctl /usr/local/bin/
# Unstripped binaries serve as their own symbol files (rust.md: /symbols).
RUN mkdir -p /symbols && ln -s /usr/local/bin/tikv-server /symbols/tikv-server \
 && ln -s /usr/local/bin/tikv-ctl /symbols/tikv-ctl
EXPOSE 20160 20180
CMD ["/usr/local/bin/tikv-server"]
