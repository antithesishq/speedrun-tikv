# The hegel driver (Python), with the Antithesis Python SDK, PyMySQL and fuse-nfs.
# Its tag is a content hash of this directory and never depends on the SUT ref.
# fuse-nfs mounts the NFS backup export at /mnt/backup so `br` (published by tidb1 into the
# /tools volume, the same version as the SUT) can run log and full backups to local:///mnt/backup.
FROM debian:trixie AS fusenfs
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      build-essential autoconf automake libtool pkg-config libnfs-dev libfuse-dev ca-certificates \
 && rm -rf /var/lib/apt/lists/*
ARG FUSE_NFS_COMMIT=6889a5b5a552521a0ba0b955950b635924ba3c29
ADD https://github.com/sahlberg/fuse-nfs/archive/${FUSE_NFS_COMMIT}.tar.gz /src/fuse-nfs.tar.gz
RUN cd /src && tar xzf fuse-nfs.tar.gz && cd fuse-nfs-${FUSE_NFS_COMMIT} \
 && ./setup.sh && ./configure --prefix=/usr/local && make -j"$(nproc)" \
 && install -m 0755 fuse/fuse-nfs /usr/local/bin/fuse-nfs

FROM python:3.15-slim-trixie
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      libnfs14 libfuse2t64 fuse3 curl jq netcat-openbsd default-mysql-client procps ca-certificates \
 && rm -rf /var/lib/apt/lists/* && mkdir -p /mnt/backup /tools
RUN pip install --no-cache-dir hegeltest==0.5.7 antithesis==0.4.1 PyMySQL==1.2.4
COPY --from=fusenfs /usr/local/bin/fuse-nfs /usr/local/bin/fuse-nfs
COPY pyproject.toml /driver/pyproject.toml
COPY tidb_driver /driver/tidb_driver
# Antithesis catalogs and instruments the Python code under /opt/antithesis/catalog.
RUN mkdir -p /opt/antithesis && ln -s /driver /opt/antithesis/catalog \
 && cd /driver && python -c 'import antithesis, hegel, pymysql, tidb_driver.main'
COPY first_start_workload serial_driver_wait /opt/antithesis/test/v1/main/
COPY entrypoint.sh /entrypoint.sh
RUN chmod 755 /opt/antithesis/test/v1/main/* /entrypoint.sh
WORKDIR /driver
ENTRYPOINT ["/entrypoint.sh"]
