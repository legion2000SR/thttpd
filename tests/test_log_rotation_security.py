"""Regression checks for log rotation's pathname protections.

Run after building thttpd: python3 tests/test_log_rotation_security.py
"""
import os
import pathlib
import pwd
import socket
import subprocess
import tempfile

SERVER = pathlib.Path(__file__).resolve().parent.parent / "thttpd"


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def check_rejected(log_path, root, user):
    config = root / "server.conf"
    config.write_text(
        f"port={available_port()}\nprotocol=ipv4\n"
        f"dir={root}\nuser={user}\nchroot=0\n"
        f"logfile={log_path}\nlog_rotate_size=1\n"
        "log_rotate_keep=3\nworkers=1\n"
    )
    result = subprocess.run(
        [str(SERVER), "-C", str(config), "-D"],
        cwd=root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=5,
        check=False,
    )
    assert result.returncode != 0, (
        "server accepted an unsafe rotation path"
    )


def main():
    if not SERVER.is_file():
        raise SystemExit("build thttpd before running this test")
    user = pwd.getpwuid(os.geteuid()).pw_name
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        os.chmod(root, 0o700)
        (root / "index.html").write_text("test")

        # The lock file must not follow a symlink to an unrelated file.
        victim = root / "victim"
        victim.write_text("unchanged")
        (root / "access.log.rotate.lock").symlink_to(victim)
        check_rejected(root / "access.log", root, user)
        assert victim.read_text() == "unchanged"
        (root / "access.log.rotate.lock").unlink()

        # A pre-existing access-log symlink must also be rejected.
        (root / "access.log").symlink_to(victim)
        check_rejected(root / "access.log", root, user)
        assert victim.read_text() == "unchanged"
        (root / "access.log").unlink()

        # A directory writable by other users is not a safe log target.
        os.chmod(root, 0o777)
        check_rejected(root / "access.log", root, user)

    print("log rotation pathname security: PASS")


if __name__ == "__main__":
    main()
