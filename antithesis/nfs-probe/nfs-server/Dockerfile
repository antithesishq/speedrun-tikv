# User-space NFS server: NFS-Ganesha + VFS FSAL, exporting /export over NFSv4.x and NFSv3.
FROM ubuntu:24.04
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends nfs-ganesha nfs-ganesha-vfs rpcbind \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /export /var/lib/nfs/ganesha /var/run/ganesha \
 && chmod 0777 /export
COPY ganesha.conf /etc/ganesha/ganesha.conf
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 111 2049 20048
ENTRYPOINT ["/entrypoint.sh"]
