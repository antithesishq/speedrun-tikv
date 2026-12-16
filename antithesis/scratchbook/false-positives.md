
## nfs-data-stall-wedges-tikv (known-bug-5b, `98cb6a8b`, vtime 635.92): harness-caused

Guarantee 4 failed because four TiKV containers that Antithesis's node-termination fault stopped while they were stuck in kernel NFS I/O (hard mount) were never restarted; the platform restarted other stopped nodes within ~2 s. tikv1 hit the same NFS stall, was not stopped, and recovered on its own. All containers share one guest kernel, so stuck NFS client state survives a container "termination" in a way a real node loss would not. Adversarial review: [adversarial/nfs-data-stall-wedges-tikv.md](adversarial/nfs-data-stall-wedges-tikv.md). Harness fix: don't terminate TiKV nodes while their storage is on a hard NFS mount, or make sure stopped containers are restarted.
