#!/usr/bin/env python3
"""Compare stock thttpd 2.26 and L2K on the same Linux runner."""
import argparse, os, pathlib, socket, subprocess, tempfile, time, json, concurrent.futures, statistics, threading

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def descendants(pid):
    result={pid}
    for _ in range(8):
        found=set(result)
        for path in pathlib.Path("/proc").glob("[0-9]*/status"):
            try:
                lines=path.read_text().splitlines()
                ppid=int(next(x.split()[1] for x in lines if x.startswith("PPid:")))
                if ppid in result: found.add(int(path.parent.name))
            except (OSError, StopIteration, ValueError): pass
        if found==result: break
        result=found
    return sorted(result)

def listener_pids(port):
    """Find processes owning the listening socket, including detached daemons."""
    inode_set=set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in pathlib.Path(table).read_text().splitlines()[1:]:
            fields=line.split()
            if int(fields[1].rsplit(":",1)[1],16)==port and fields[3]=="0A":
                inode_set.add(fields[9])
    owners=set()
    for proc in pathlib.Path("/proc").glob("[0-9]*"):
        try:
            for fd in (proc/"fd").iterdir():
                try:
                    target=os.readlink(fd)
                    if target.startswith("socket:[") and target[8:-1] in inode_set:
                        owners.add(int(proc.name))
                        break
                except (OSError, ValueError): pass
        except (OSError, ValueError): pass
    return owners

def memory(pid,port):
    # The server deliberately sets PR_SET_DUMPABLE=0 after dropping privileges.
    # Read smaps_rollup via sudo (root/CAP_SYS_PTRACE) without weakening security.
    tracked=set(descendants(pid))
    tracked.update(listener_pids(port))
    for owner in list(tracked):
        tracked.update(descendants(owner))
    if not tracked:
        raise RuntimeError(f"No server processes for port {port}")
    rss=pss=0
    measured=[]
    for child in sorted(tracked):
        path=f"/proc/{child}/smaps_rollup"
        result=subprocess.run(["sudo","-n","cat",path],capture_output=True,text=True)
        if result.returncode:
            raise RuntimeError(f"Cannot read {path}: {result.stderr.strip()}")
        lines=result.stdout.splitlines()
        try:
            rss+=int(next(x.split()[1] for x in lines if x.startswith("Rss:")))
            pss+=int(next(x.split()[1] for x in lines if x.startswith("Pss:")))
        except (StopIteration,ValueError) as exc:
            raise RuntimeError(f"Incomplete smaps_rollup for PID {child}") from exc
        measured.append(child)
    if rss<=0 or pss<=0:
        raise RuntimeError(f"Invalid memory sample: rss={rss} pss={pss}")
    return {"rss_kib":rss,"pss_kib":pss,"processes":len(measured),"pids":measured}

def get(port):
    with socket.create_connection(("127.0.0.1",port),timeout=3) as s:
        s.settimeout(3)
        s.sendall(b"GET /payload.bin HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        data=bytearray()
        while True:
            chunk=s.recv(65536)
            if not chunk: break
            data.extend(chunk)
        assert b" 200 " in data.split(b"\r\n",1)[0] and len(data.partition(b"\r\n\r\n")[2])==4096

def run(label,command,port):
    # Keep the daemon alive in foreground so the wrapper can clean it up.
    # Drain stderr to a file: a busy server must not block on an unread pipe.
    with tempfile.TemporaryFile() as logs:
        p=subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=logs)
        try:
            for i in range(80):
                if p.poll() is not None:
                    logs.seek(0)
                    raise RuntimeError(f"{label} exited: {logs.read().decode(errors='replace')[:1500]}")
                try:
                    get(port)
                    break
                except (OSError, AssertionError):
                    time.sleep(.1)
            else:
                raise RuntimeError(f"{label} not ready")

            # Idle samples are collected after warm-up using the same process
            # tree accounting that will be used for the loaded sample.
            idle_samples=[memory(p.pid,port) for _ in range(3)]
            idle={
                "rss_kib":round(statistics.median(s["rss_kib"] for s in idle_samples)),
                "pss_kib":round(statistics.median(s["pss_kib"] for s in idle_samples)),
                "processes":max(s["processes"] for s in idle_samples)
            }
            stop=threading.Event()

            def load_worker():
                completed=0
                while not stop.is_set():
                    get(port)
                    completed+=1
                return completed

            # Sustain load while sampling repeatedly rather than grabbing a
            # single instantaneous reading while a short batch finishes.
            with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
                start=time.perf_counter()
                futures=[pool.submit(load_worker) for _ in range(24)]
                samples=[]
                try:
                    for _ in range(8):
                        time.sleep(.2)
                        if p.poll() is not None:
                            raise RuntimeError(f"{label} terminated under load")
                        samples.append(memory(p.pid,port))
                finally:
                    stop.set()
                completed=sum(f.result(timeout=15) for f in futures)
                elapsed=time.perf_counter()-start
            if completed < 24:
                raise RuntimeError(f"Insufficient successful loaded requests: {completed}")
            under_load={
                "rss_kib_median":round(statistics.median(s["rss_kib"] for s in samples)),
                "pss_kib_median":round(statistics.median(s["pss_kib"] for s in samples)),
                "rss_kib_peak":max(s["rss_kib"] for s in samples),
                "pss_kib_peak":max(s["pss_kib"] for s in samples),
                "samples":len(samples),
                "processes_max":max(s["processes"] for s in samples)
            }
            return {"name":label,"idle":idle,"under_load":under_load,
                    "completed_requests":completed,
                    "elapsed_seconds":round(elapsed,3),
                    "requests_per_second":round(completed/elapsed,1)}
        finally:
            p.terminate()
            try: p.wait(timeout=4)
            except subprocess.TimeoutExpired: p.kill();p.wait()

def main():
    a=argparse.ArgumentParser()
    a.add_argument("--stock",required=True)
    a.add_argument("--fork",required=True)
    args=a.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root=pathlib.Path(tmp)
        (root/"payload.bin").write_bytes(b"x"*4096)
        os.chmod(root,0o755)
        p1,p2=free_port(),free_port()
        while p2==p1:
            p2=free_port()
        conf=root/"fork.conf"
        conf.write_text(f"port={p2}\nprotocol=ipv4\ndir={root}\nuser=nobody\nchroot=0\nworkers=1\nkeepalive=0\nphp_enabled=0\nddos_enabled=0\n")
        # Stock runs without -r (which requests chroot); -D keeps foreground.
        results=[
            run("stock-2.26",[args.stock,"-D","-p",str(p1),"-d",str(root),"-u","nobody"],p1),
            run("l2k-one-worker",[args.fork,"-D","-C",str(conf)],p2),
        ]
        print(json.dumps(results,indent=2))
        print("PSS uses smaps_rollup (no RSS fallback); eight concurrent-load samples per server; no claim of production capacity.")
if __name__=="__main__":main()
