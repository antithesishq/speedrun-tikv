# User-space NFS server for the TiKV data directories and the backup target:
# NFS-Ganesha + VFS FSAL, NFSv3/v4, exports /export/tikv1..6 and /export/backup.
# Recipe verified in Antithesis by the NFS probe (scratchbook/runs/setup-0-2-nfs-probe.md).
FROM ubuntu:24.04
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      nfs-ganesha nfs-ganesha-vfs rpcbind procps iproute2 \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /export /var/lib/nfs/ganesha /var/run/ganesha \
 && chmod 0777 /export
COPY ganesha.conf /etc/ganesha/ganesha.conf
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 111 2049 20048
ENTRYPOINT ["/entrypoint.sh"]
