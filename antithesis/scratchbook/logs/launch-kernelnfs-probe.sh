#!/bin/sh
# kernel-NFS probe (v8.5.2): confirm custom.nfs.enable gives the guest a kernel NFS client and tikv/tidb mount nfs4 vers=4.1 hard
cd /home/exedev/linkedin-tidb
snouty --json launch \
  --launcher simulation \
  --param attrs.tool=speedrun --param attrs.customer=linkedin-tidb --param attrs.system=tidb \
  --param attrs.purpose=setup --param attrs.build=prefix --param attrs.ref=a150e456 \
  --param attrs.plugin_version=0.3.0 --param attrs.focus=kernel-nfs \
  --param custom.nfs.enable=true \
  --param "custom.exclude_from_faults=linkedin-tidb-driver" \
  --param custom.memory=20 \
  --config antithesis/config-prefix-kernelnfs \
  --duration 10 \
  --source "speedrun-linkedin-tidb-prefix" \
  --test-name "speedrun/linkedin-tidb/tidb@a150e456" \
  --description "speedrun kernel-NFS probe (v8.5.2): kernel NFS client via custom.nfs.enable; setup and mounts only"
