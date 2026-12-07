#!/usr/bin/env python3
"""Verified rolling replacement of thttpd on Linux.

Both generations must use reuse_port=1 and different metrics_socket paths.
The old generation is not signalled until the replacement reports its own
PID and has demonstrably served an HTTP request. No privilege escalation,
shell execution, inherited listening descriptors or PID guessing.
"""
import argparse
import json
import os
from pathlib import Path
import pwd
import signal
import socket
import subprocess
import sys
import time


def settings(path):
    result = {}
    for number, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip().lower(), val.strip()
        if key in result and key in ("metrics_socket", "pidfile", "port",
                                     "protocol", "host", "dir", "reuse_port"):
            raise ValueError(f"{path}:{number}: duplicate {key}")
        result[key] = val
    return result


def host_socket_path(config):
    name = config["metrics_socket"]
    if not name.startswith("/") or ".." in Path(name).parts:
        raise ValueError("metrics_socket must be an absolute path")
    if config.get("chroot", "0") == "1":
        return Path(config["dir"]) / name.lstrip("/")
    return Path(name)


def effective_user(config):
    user = config.get("user", "nobody")
    return pwd.getpwnam(user)


def snapshot(path, user):
    # The server intentionally accepts metrics connections only from its
    # runtime UID, even if the controller itself is root.
    code = (
        "import socket,sys\n"
        "s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)\n"
        "s.settimeout(1)\n"
        "s.connect(sys.argv[1])\n"
        "data=s.recv(4096)\n"
        "sys.stdout.buffer.write(data)\n"
    )

    def become_runtime_user():
        if os.geteuid() == 0:
            os.setgroups([])
            os.setgid(user.pw_gid)
            os.setuid(user.pw_uid)

    if os.geteuid() != 0 and os.geteuid() != user.pw_uid:
        raise ValueError("run controller as root or the daemon runtime user")
    response = subprocess.run(
        [sys.executable, "-c", code, str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3,
        preexec_fn=become_runtime_user if os.geteuid() == 0 else None,
    )
    if response.returncode or not response.stdout:
        raise RuntimeError(f"metrics unavailable: {response.stderr.decode(errors='replace')}")
    value = json.loads(response.stdout)
    if value.get("event") != "thttpd.metrics":
        raise RuntimeError("unexpected metrics response")
    return value


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as stream:
            return stream.read().split(") ", 1)[1][0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


def request(port, host, url):
    with socket.create_connection(("127.0.0.1", port), timeout=1) as stream:
        stream.settimeout(1)
        data = (f"GET {url} HTTP/1.1\r\nHost: {host}\r\n"
                "Connection: close\r\n\r\n").encode()
        stream.sendall(data)
        return stream.recv(512).startswith(b"HTTP/")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old-config", type=Path, required=True)
    parser.add_argument("--new-config", type=Path, required=True)
    parser.add_argument("--old-pid", type=int, required=True)
    parser.add_argument("--binary", type=Path, default=Path("./thttpd"))
    parser.add_argument("--health-host", default="localhost")
    parser.add_argument("--health-path", default="/")
    parser.add_argument("--startup-timeout", type=float, default=15)
    parser.add_argument("--drain-timeout", type=float, default=15)
    args = parser.parse_args()

    if args.old_pid <= 1 or args.startup_timeout <= 0:
        parser.error("invalid PID or timeout")
    if (not args.health_path.startswith("/") or
        "\r" in args.health_path or "\n" in args.health_path or
        any(ch in args.health_host for ch in "\r\n") or
        not args.health_host):
        parser.error("invalid HTTP health probe")

    old, new = settings(args.old_config), settings(args.new_config)
    if old.get("reuse_port") != "1" or new.get("reuse_port") != "1":
        parser.error("both live generations require reuse_port=1")
    if not all(old.get(k) == new.get(k) for k in ("port", "protocol", "host")):
        parser.error("listener port/protocol/host must match across generations")
    if old.get("protocol") != "ipv4" or old.get("host") not in ("127.0.0.1", "localhost"):
        parser.error("this controller requires an explicit IPv4 loopback listener")
    if not old.get("metrics_socket") or not new.get("metrics_socket"):
        parser.error("both generations require distinct metrics_socket paths")
    if host_socket_path(old) == host_socket_path(new):
        parser.error("metrics_socket must differ between generations")
    if old.get("pidfile") and old.get("pidfile") == new.get("pidfile"):
        parser.error("new pidfile must not overwrite the old pidfile")

    try:
        # The 'user=' setting only determines the account when started
        # as root. An already-unprivileged daemon runs as its caller.
        # The old authenticated socket's owner is the authoritative UID.
        if old.get("user") != new.get("user"):
            raise ValueError("configured worker user must not change during handoff")
        old_uid = host_socket_path(old).stat().st_uid
        owner_old = pwd.getpwuid(old_uid)
        owner_new = owner_old
        if os.geteuid() != 0 and os.geteuid() != old_uid:
            raise ValueError("controller must run as root or the active daemon UID")
        old_data = snapshot(host_socket_path(old), owner_old)
        if old_data.get("pid") != args.old_pid or not alive(args.old_pid):
            raise ValueError("old PID does not match its authenticated metrics socket")
        # Preflight is side-effect-free: no listeners are opened and old
        # service remains untouched on validation failure.
        binary = args.binary.resolve(strict=True)
        checked = subprocess.run(
            [str(binary), "-C", str(args.new_config.resolve()), "--check-config"],
            capture_output=True, timeout=15,
        )
        if checked.returncode:
            raise ValueError("candidate configuration rejected: " +
                             checked.stderr.decode(errors="replace"))
        old_pidfd = os.pidfd_open(args.old_pid) if hasattr(os, "pidfd_open") else None
        def drop_for_unprivileged_start():
            if os.geteuid() == 0 and new.get("chroot", "0") != "1":
                os.setgroups([])
                os.setgid(owner_new.pw_gid)
                os.setuid(owner_new.pw_uid)

        candidate = subprocess.Popen(
            [str(binary), "-C", str(args.new_config.resolve()), "-D"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            preexec_fn=drop_for_unprivileged_start if os.geteuid() == 0 else None,
        )
        cutover = False
        try:
            deadline = time.monotonic() + args.startup_timeout
            new_path = host_socket_path(new)
            initial = None
            while time.monotonic() < deadline:
                if candidate.poll() is not None:
                    raise RuntimeError(f"candidate exited {candidate.returncode}: " +
                                       candidate.stderr.read().decode(errors="replace"))
                try:
                    initial = snapshot(new_path, owner_new)
                    if initial.get("pid") == candidate.pid:
                        break
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError("candidate did not publish authenticated readiness")

            # Confirm this exact generation is accepting, not merely that
            # an old SO_REUSEPORT peer is answering health requests.
            for _ in range(60):
                if candidate.poll() is not None:
                    raise RuntimeError("candidate exited during health checks")
                try:
                    request(int(new["port"]), args.health_host, args.health_path)
                    current = snapshot(new_path, owner_new)
                    if current.get("accepted_total", 0) > initial.get("accepted_total", 0):
                        break
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError("candidate has not accepted a probe connection")

            # Last identity check before sending a signal; pidfds eliminate
            # PID reuse races on modern Linux kernels.
            if snapshot(host_socket_path(old), owner_old).get("pid") != args.old_pid:
                raise RuntimeError("old process identity changed")
            if old_pidfd is not None and hasattr(signal, "pidfd_send_signal"):
                signal.pidfd_send_signal(old_pidfd, signal.SIGUSR1, None, 0)
            else:
                os.kill(args.old_pid, signal.SIGUSR1)
            cutover = True
            print(f"Cutover: new supervisor PID {candidate.pid}, old PID {args.old_pid} draining")
            limit = time.monotonic() + args.drain_timeout
            while alive(args.old_pid) and time.monotonic() < limit:
                if candidate.poll() is not None:
                    raise RuntimeError("replacement exited after cutover; old drain already initiated")
                time.sleep(0.1)
            if alive(args.old_pid):
                print("Old generation is still draining; new generation remains running.",
                      file=sys.stderr)
            print(f"Active new supervisor PID: {candidate.pid}")
            return 0
        except Exception:
            if not cutover and candidate.poll() is None:
                # Roll back ONLY before the old generation is signalled.
                candidate.terminate()
                try:
                    candidate.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    candidate.kill()
            # After cutover the replacement must remain running, even if
            # the old drain times out or its PID disappears unexpectedly.
            raise
        finally:
            if old_pidfd is not None:
                os.close(old_pidfd)
            candidate.stderr.close()
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"Rolling reload aborted: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
