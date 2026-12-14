snouty --json launch \
  --launcher simulation \
  --param attrs.tool=speedrun --param attrs.customer=linkedin-tidb --param attrs.system=tidb \
  --param attrs.purpose=setup --param attrs.build=nfsprobe3 --param attrs.ref=nfsprobe \
  --param attrs.plugin_version=0.3.0 --param attrs.focus=broad \
  --config antithesis/nfs-probe/config \
  --duration 5 \
  --source "speedrun-linkedin-tidb-nfsprobe" \
  --test-name "speedrun/linkedin-tidb/nfsprobe@v3" \
  --description "speedrun setup #2: nfs probe v3 (server seccomp unconfined for open_by_handle_at)"
