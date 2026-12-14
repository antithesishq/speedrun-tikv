snouty --json launch \
  --launcher simulation \
  --param attrs.tool=speedrun --param attrs.customer=linkedin-tidb --param attrs.system=tidb \
  --param attrs.purpose=setup --param attrs.build=nfsprobe --param attrs.ref=nfsprobe \
  --param attrs.plugin_version=0.3.0 --param attrs.focus=broad \
  --config antithesis/nfs-probe/config \
  --duration 5 \
  --source "speedrun-linkedin-tidb-nfsprobe" \
  --test-name "speedrun/linkedin-tidb/nfsprobe@v1" \
  --description "speedrun setup #0: can a container mount NFS (kernel nfs4 / fuse-nfs v3) inside the guest"
