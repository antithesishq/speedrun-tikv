#!/usr/bin/env python3
"""NFS probe: can a container mount an NFS share inside the Antithesis guest?

Tries kernel NFS (v4.1, v4.0, v3) and user-space NFS over FUSE (fuse-nfs/libnfs),
runs a write/fsync/rename/read test on each mount that works, emits Antithesis
setup-complete, then re-tests every 30 s forever. One JSON line per event, to
stdout and to $ANTITHESIS_OUTPUT_DIR/probe.jsonl when that is set.
"""
import json, os, socket, subprocess, sys, time

SERVER = os.environ.get("NFS_SERVER", "linkedin-tidb-nfs")
EXPORT = "/export"
KMNT, FMNT = "/mnt/knfs", "/mnt/fnfs"
OUT = os.environ.get("ANTITHESIS_OUTPUT_DIR")
OP_TIMEOUT = 25  # seconds before a mount/test is reported as hung


def log(event, **kw):
    rec = {"probe": "nfs", "ts": round(time.time(), 3), "event": event}
    rec.update(kw)
    line = json.dumps(rec, sort_keys=False)
    print(line, flush=True)
    if OUT:
        try:
            os.makedirs(OUT, exist_ok=True)
            with open(os.path.join(OUT, "probe.jsonl"), "a") as f:
                f.write(line + "\n")
        except OSError as e:
            print(json.dumps({"probe": "nfs", "event": "log_write_error", "error": str(e)}), flush=True)


def run(cmd, timeout=OP_TIMEOUT):
    """Run cmd; never block longer than timeout (a process stuck in D state is abandoned)."""
    t0 = time.time()
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except OSError as e:
        return {"rc": None, "out": str(e), "secs": 0.0, "hung": False}
    while p.poll() is None:
        if time.time() - t0 > timeout:
            p.kill()
            time.sleep(0.5)
            return {"rc": p.poll(), "out": "timed out after %ss" % timeout,
                    "secs": round(time.time() - t0, 2), "hung": True}
        time.sleep(0.1)
    return {"rc": p.returncode, "out": p.stdout.read().strip()[-2000:],
            "secs": round(time.time() - t0, 2), "hung": False}


def fstest_child(d):
    """Runs in a subprocess: write, fsync, rename, read back, fallocate."""
    r = {"dir": d}
    tag = "%d-%d" % (os.getpid(), int(time.time() * 1000))
    tmp, final = os.path.join(d, "probe-%s.tmp" % tag), os.path.join(d, "probe-%s.dat" % tag)
    data = os.urandom(64 * 1024)
    step = "create"
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
        step = "write"
        os.write(fd, data)
        step = "fsync"
        os.fsync(fd)
        r["fsync"] = "ok"
        os.close(fd)
        step = "rename"
        os.rename(tmp, final)
        dfd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(dfd)
            r["dir_fsync"] = "ok"
        except OSError as e:
            r["dir_fsync"] = "err: %s" % e
        os.close(dfd)
        r["rename"] = "ok"
        step = "read"
        with open(final, "rb") as f:
            back = f.read()
        r["readback"] = "ok" if back == data else "MISMATCH len=%d" % len(back)
        try:
            fd = os.open(final, os.O_RDWR)
            os.posix_fallocate(fd, 0, 1 << 20)
            os.close(fd)
            r["fallocate"] = "ok, size=%d" % os.stat(final).st_size
        except OSError as e:
            r["fallocate"] = "err: %s" % e
        step = "unlink"
        os.unlink(final)
        r["result"] = "ok" if r["readback"] == "ok" else "fail"
    except OSError as e:
        r["result"] = "fail"
        r["failed_step"] = step
        r["error"] = "%s: %s" % (type(e).__name__, e)
    print(json.dumps(r))


def fstest(d):
    res = run([sys.executable, "-u", "/probe.py", "fstest", d])
    if res["hung"]:
        return {"result": "hung", "secs": res["secs"]}
    try:
        out = json.loads(res["out"].splitlines()[-1])
    except (ValueError, IndexError):
        out = {"result": "fail", "error": res["out"]}
    out["secs"] = res["secs"]
    return out


def is_mounted(path):
    with open("/proc/self/mounts") as f:
        return any(l.split()[1] == path for l in f)


def environment():
    fs = open("/proc/filesystems").read().split()
    log("environment",
        uname_r=os.uname().release,
        proc_filesystems={k: (k in fs) for k in ("nfs", "nfs4", "fuse", "fuseblk")},
        dev_fuse_exists=os.path.exists("/dev/fuse"),
        nfs_module_dir_exists=os.path.isdir("/sys/module/nfs"),
        hostname=socket.gethostname())


def wait_for_server(limit=180):
    t0 = time.time()
    last = None
    while time.time() - t0 < limit:
        try:
            socket.create_connection((SERVER, 2049), timeout=3).close()
            log("server_reachable", server=SERVER, port=2049, waited_secs=round(time.time() - t0, 1))
            return True
        except OSError as e:
            last = str(e)
            time.sleep(2)
    log("server_unreachable", server=SERVER, port=2049, error=last, waited_secs=limit)
    return False


KERNEL_ATTEMPTS = [
    ("nfs4.1", ["mount", "-t", "nfs4", "-o", "vers=4.1,hard,timeo=600", "%s:%s" % (SERVER, EXPORT), KMNT]),
    ("nfs4.0", ["mount", "-t", "nfs4", "-o", "vers=4.0,hard,timeo=600", "%s:%s" % (SERVER, EXPORT), KMNT]),
    ("nfs3", ["mount", "-t", "nfs", "-o",
              "vers=3,proto=tcp,port=2049,mountport=20048,mountproto=tcp,nolock,hard,timeo=600",
              "%s:%s" % (SERVER, EXPORT), KMNT]),
]
# v3 first: libnfs 5.0.2's NFSv4 client mounts but every write fails with ERANGE.
# NFSv3 via libnfs looks up MOUNT/NFS ports through rpcbind on the server.
FUSE_ATTEMPTS = [
    ("fuse-nfs-v3", ["fuse-nfs", "-n", "nfs://%s%s?version=3" % (SERVER, EXPORT), "-m", FMNT]),
    ("fuse-nfs-v4", ["fuse-nfs", "-n", "nfs://%s%s?version=4" % (SERVER, EXPORT), "-m", FMNT]),
]
FUSE_RETRY_SECS, FUSE_RETRY_INTERVAL = 120, 2


def try_mounts(kind, attempts, mnt, retry_secs=0, interval=2):
    """Try each variant in order; repeat the whole round until one works or retry_secs pass."""
    t0 = time.time()
    rnd = 0
    while True:
        rnd += 1
        for label, cmd in attempts:
            if is_mounted(mnt):
                run(["umount", "-l", mnt], timeout=15)
            res = run(cmd, timeout=60)
            ok = res["rc"] == 0 and is_mounted(mnt)
            rec = {"kind": kind, "variant": label, "round": rnd,
                   "elapsed_secs": round(time.time() - t0, 1), "cmd": " ".join(cmd),
                   "rc": res["rc"], "output": res["out"], "secs": res["secs"], "mounted": ok}
            if res["hung"]:
                rec["hung"] = True
            if ok:
                t = fstest(mnt)
                rec["fstest"] = t
                if t.get("result") == "ok":
                    rec["status"] = "ok"
                    log("mount_attempt", **rec)
                    log("mount_summary", kind=kind, status="ok", variant=label, rounds=rnd,
                        elapsed_secs=round(time.time() - t0, 1))
                    return label
                # Mounted but I/O broken: record it, unmount, try the next variant.
                rec["status"] = "mounted_but_io_failed"
                rec["umount"] = run(["umount", "-l", mnt], timeout=15)
            else:
                rec["status"] = "failed"
            log("mount_attempt", **rec)
        if time.time() - t0 + interval > retry_secs:
            break
        time.sleep(interval)
    log("mount_summary", kind=kind, status="all_failed", rounds=rnd,
        elapsed_secs=round(time.time() - t0, 1))
    return None


def setup_complete():
    line = json.dumps({"antithesis_setup": {"status": "complete", "details": {"probe": "nfs"}}})
    if OUT:
        os.makedirs(OUT, exist_ok=True)
        with open(os.path.join(OUT, "sdk.jsonl"), "a") as f:
            f.write(line + "\n")
    print(line, flush=True)


def main():
    environment()
    wait_for_server()
    mounts = {}
    k = try_mounts("kernel_nfs", KERNEL_ATTEMPTS, KMNT)
    if k:
        mounts["kernel_nfs:" + k] = KMNT
    f = try_mounts("fuse_nfs", FUSE_ATTEMPTS, FMNT, FUSE_RETRY_SECS, FUSE_RETRY_INTERVAL)
    if f:
        mounts["fuse_nfs:" + f] = FMNT
    log("summary", kernel_nfs=k or "failed", fuse_nfs=f or "failed")
    setup_complete()
    n = 0
    while True:
        time.sleep(30)
        n += 1
        if not mounts:
            log("heartbeat", iteration=n, mounts="none")
        for name, mnt in mounts.items():
            log("periodic_fstest", iteration=n, mount=name, **fstest(mnt))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "fstest":
        fstest_child(sys.argv[2])
    else:
        main()
