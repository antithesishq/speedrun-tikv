# TiKV node image: the pinned, instrumented TiKV image (antithesis/tikv/Dockerfile, unchanged)
# plus fuse-nfs (user-space NFSv3 client over FUSE), nfs-common + netbase (mount.nfs4, kernel mode)
# and the node entrypoint, which mounts the store's NFS export at /data (unless NFS_DATA=local) and the backup export at
# /mnt/backup, then runs tikv-server under the supervisor (config/supervise.sh, mounted by compose).
#
# The SUT binary comes only from the base image, chosen by SUT_SHORT (the 8-char SUT ref):
#   linkedin-tidb-tikv:<SUT_SHORT>   built from antithesis/tikv/Dockerfile at SUT_REF.
# The pre-fix override changes SUT_REF, SUT_SHORT and the image tag together.
ARG SUT_SHORT=a1fdd6a5
# RUST_TOOLCHAIN is accepted only so compose can carry the toolchain the base image was built with
# (antithesis/tikv/Dockerfile needs it for older refs); this layer does not use it.
ARG RUST_TOOLCHAIN=nightly-2026-01-30

FROM debian:bookworm AS fusenfs
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      build-essential autoconf automake libtool pkg-config libnfs-dev libfuse-dev ca-certificates \
 && rm -rf /var/lib/apt/lists/*
# fuse-nfs isn't packaged for Debian; build a pinned commit (same as the NFS probe).
ARG FUSE_NFS_COMMIT=6889a5b5a552521a0ba0b955950b635924ba3c29
ADD https://github.com/sahlberg/fuse-nfs/archive/${FUSE_NFS_COMMIT}.tar.gz /src/fuse-nfs.tar.gz
RUN cd /src && tar xzf fuse-nfs.tar.gz && cd fuse-nfs-${FUSE_NFS_COMMIT} \
 && ./setup.sh && ./configure --prefix=/usr/local && make -j"$(nproc)" \
 && install -m 0755 fuse/fuse-nfs /usr/local/bin/fuse-nfs

FROM linkedin-tidb-tikv:${SUT_SHORT}
ARG SUT_REF
# The base image records its ref; refuse a node layer whose SUT_REF disagrees with it.
RUN if [ -n "${SUT_REF}" ] && [ "${SUT_REF}" != "${SPEEDRUN_SUT_REF}" ]; then \
      echo "SUT_REF=${SUT_REF} but base image has SPEEDRUN_SUT_REF=${SPEEDRUN_SUT_REF}" >&2; exit 1; fi
RUN apt-get update && apt-get install -y --no-install-recommends libnfs13 libfuse2 nfs-common netbase netcat-openbsd jq \
 && rm -rf /var/lib/apt/lists/* && mkdir -p /data /mnt/backup
COPY --from=fusenfs /usr/local/bin/fuse-nfs /usr/local/bin/fuse-nfs
COPY entrypoint.sh /usr/local/bin/tikv-node-entrypoint.sh
RUN chmod 0755 /usr/local/bin/tikv-node-entrypoint.sh && fuse-nfs --help >/dev/null 2>&1 || true
ENTRYPOINT ["/usr/local/bin/tikv-node-entrypoint.sh"]
