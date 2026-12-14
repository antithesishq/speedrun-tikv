# TiDB node image: the pinned, instrumented TiDB image (antithesis/tidb/Dockerfile, unchanged;
# tidb-server + br) plus fuse-nfs, nfs-common + netbase (mount.nfs4, kernel mode) and the node
# entrypoint, which mounts the NFS backup export at /mnt/backup (so SQL BACKUP/RESTORE run by this
# tidb-server share local:///mnt/backup with every TiKV), optionally publishes the br binary to
# /tools for the driver's operator actions, then runs tidb-server under the supervisor
# (config/supervise.sh, mounted by compose).
#
# The SUT binaries come only from the base image, chosen by SUT_SHORT (the 8-char SUT ref):
#   linkedin-tidb-tidb:<SUT_SHORT>   built from antithesis/tidb/Dockerfile at SUT_REF.
# The pre-fix override changes SUT_REF, SUT_SHORT and the image tag together.
ARG SUT_SHORT=8b857efa
# TOOLCHAIN_IMAGE is accepted only so compose can carry the toolchain the base image was built with
# (antithesis/tidb/Dockerfile needs it for older refs); this layer does not use it.
ARG TOOLCHAIN_IMAGE=golang:1.25.12-bookworm

FROM debian:bookworm AS fusenfs
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      build-essential autoconf automake libtool pkg-config libnfs-dev libfuse-dev ca-certificates \
 && rm -rf /var/lib/apt/lists/*
ARG FUSE_NFS_COMMIT=6889a5b5a552521a0ba0b955950b635924ba3c29
ADD https://github.com/sahlberg/fuse-nfs/archive/${FUSE_NFS_COMMIT}.tar.gz /src/fuse-nfs.tar.gz
RUN cd /src && tar xzf fuse-nfs.tar.gz && cd fuse-nfs-${FUSE_NFS_COMMIT} \
 && ./setup.sh && ./configure --prefix=/usr/local && make -j"$(nproc)" \
 && install -m 0755 fuse/fuse-nfs /usr/local/bin/fuse-nfs

FROM linkedin-tidb-tidb:${SUT_SHORT}
ARG SUT_REF
RUN if [ -n "${SUT_REF}" ] && [ "${SUT_REF}" != "${SPEEDRUN_SUT_REF}" ]; then \
      echo "SUT_REF=${SUT_REF} but base image has SPEEDRUN_SUT_REF=${SPEEDRUN_SUT_REF}" >&2; exit 1; fi
RUN apt-get update && apt-get install -y --no-install-recommends libnfs13 libfuse2 nfs-common netbase netcat-openbsd jq default-mysql-client \
 && rm -rf /var/lib/apt/lists/* && mkdir -p /mnt/backup
COPY --from=fusenfs /usr/local/bin/fuse-nfs /usr/local/bin/fuse-nfs
COPY entrypoint.sh /usr/local/bin/tidb-node-entrypoint.sh
RUN chmod 0755 /usr/local/bin/tidb-node-entrypoint.sh
ENTRYPOINT ["/usr/local/bin/tidb-node-entrypoint.sh"]
