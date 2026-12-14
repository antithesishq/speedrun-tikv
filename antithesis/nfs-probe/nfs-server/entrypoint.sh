#!/bin/sh
# Foreground NFS-Ganesha; its log is the container's stdout.
# rpcbind runs first: Ganesha blocks at startup trying to register NFSv3/MOUNT
# with the portmapper when there is none.
set -e
mkdir -p /export /var/lib/nfs/ganesha /var/run/ganesha /run/rpcbind
chmod 0777 /export
fstype=$(stat -f -c %T /export)
echo "nfs-server: /export fstype=${fstype} mount: $(grep ' /export ' /proc/self/mounts || echo none)"
case "$fstype" in
  overlay*) echo "nfs-server: WARNING /export is on overlayfs; VFS FSAL cannot export it (no file handles)";;
esac
echo "nfs-server: starting rpcbind"
rpcbind -w || rpcbind
echo "nfs-server: starting ganesha.nfsd, export=/export kernel=$(uname -r)"
exec ganesha.nfsd -F -L /dev/stdout -f /etc/ganesha/ganesha.conf -N NIV_EVENT
