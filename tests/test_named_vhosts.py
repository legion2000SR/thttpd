"""Black-box coverage for explicit virtual-host mappings."""
import pathlib
import pwd
import socket
import subprocess
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
SERVER = ROOT / "thttpd"


def request(port, host):
    with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
        sock.sendall(("GET / HTTP/1.1\r\nHost: " + host +
                      "\r\nConnection: close\r\n\r\n").encode())
        sock.settimeout(2)
        chunks = []
        while True:
            data = sock.recv(8192)
            if not data:
                break
            chunks.append(data)
    return b"".join(chunks)


def main():
    if not SERVER.is_file():
        raise SystemExit("build thttpd first")
    with tempfile.TemporaryDirectory() as temp:
        root = pathlib.Path(temp)
        for name, body in (("site_a", "SITE_A"), ("site_b", "SITE_B")):
            (root / name).mkdir()
            (root / name / "index.html").write_text(body)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        cfg = root / "thttpd.conf"
        cfg.write_text(
            f"port={port}\nprotocol=ipv4\ndir={root}\nchroot=0\n"
            f"user={pwd.getpwuid(__import__('os').geteuid()).pw_name}\n"
            "vhost_map=example.test:site_a\n"
            "vhost_map=other.test:site_b\n"
            "workers=1\n"
        )
        proc = subprocess.Popen([str(SERVER), "-C", str(cfg), "-D"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE)
        try:
            for _ in range(40):
                if proc.poll() is not None:
                    raise AssertionError(proc.stderr.read().decode())
                try:
                    result = request(port, "example.test")
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise AssertionError("server did not start")
            assert b"SITE_A" in result
            assert b"SITE_B" in request(port, "other.test")
            assert b"SITE_A" in request(port, "EXAMPLE.TEST")
            unknown = request(port, "unknown.test")
            assert b"404" in unknown.split(b"\r\n", 1)[0], unknown[:200]
            assert b"SITE_A" not in unknown and b"SITE_B" not in unknown
            print("named vhosts: PASS")
        finally:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    main()
