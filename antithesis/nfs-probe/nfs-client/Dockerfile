# NFS probe client: kernel NFS (mount.nfs) + user-space NFS over FUSE (fuse-nfs on libnfs).
FROM ubuntu:24.04 AS build
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      build-essential autoconf automake libtool pkg-config libnfs-dev libfuse-dev \
 && rm -rf /var/lib/apt/lists/*
# fuse-nfs is not packaged for Ubuntu; build a pinned commit.
ARG FUSE_NFS_COMMIT=6889a5b5a552521a0ba0b955950b635924ba3c29
ADD https://github.com/sahlberg/fuse-nfs/archive/${FUSE_NFS_COMMIT}.tar.gz /src/fuse-nfs.tar.gz
RUN cd /src && tar xzf fuse-nfs.tar.gz && cd fuse-nfs-${FUSE_NFS_COMMIT} \
 && ./setup.sh && ./configure --prefix=/usr/local && make -j"$(nproc)" \
 && install -m 0755 fuse/fuse-nfs /usr/local/bin/fuse-nfs

FROM ubuntu:24.04
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      nfs-common libnfs14 libfuse2t64 fuse3 python3-minimal \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /mnt/knfs /mnt/fnfs
COPY --from=build /usr/local/bin/fuse-nfs /usr/local/bin/fuse-nfs
COPY probe.py /probe.py
ENTRYPOINT ["python3", "-u", "/probe.py"]
