#!/bin/sh
# NFS-Ganesha in the foreground; its log is the container's stdout.
# /export is a tmpfs (compose): Ganesha's VFS FSAL can't export overlayfs (no file handles).
# One export per TiKV store (/export/tikv1..6) plus /export/backup (log backup / BR target).
# rpcbind runs first: Ganesha blocks at startup registering NFSv3/MOUNT without a portmapper.
set -e
mkdir -p /var/lib/nfs/ganesha /var/run/ganesha /run/rpcbind
for d in tikv1 tikv2 tikv3 tikv4 tikv5 tikv6 backup; do
  mkdir -p "/export/$d"
  chmod 0777 "/export/$d"
done
fstype=$(stat -f -c %T /export)
echo "nfs-server: /export fstype=${fstype} mount: $(grep ' /export ' /proc/self/mounts || echo none)"
case "$fstype" in
  overlay*) echo "nfs-server: WARNING /export is on overlayfs; the VFS FSAL cannot export it";;
esac
echo "nfs-server: starting rpcbind"
rpcbind -w || rpcbind
echo "nfs-server: starting ganesha.nfsd kernel=$(uname -r)"
exec ganesha.nfsd -F -L /dev/stdout -f /etc/ganesha/ganesha.conf -N NIV_EVENT
