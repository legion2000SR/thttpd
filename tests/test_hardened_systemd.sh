#!/usr/bin/env bash
# Real systemd smoke test for the opt-in hardened static backend example.
set -euo pipefail
test "$(id -u)" -eq 0 || { echo "Run with sudo" >&2; exit 1; }
command -v systemctl >/dev/null
test -d /run/systemd/system || { echo "systemd is not PID 1" >&2; exit 1; }
repo="$(cd "$(dirname "$0")/.." && pwd)"
unit=thttpd-security-ci.service
tmp="$(mktemp -d /tmp/thttpd-sec-ci.XXXXXXXX)"
cleanup() {
  systemctl stop "$unit" >/dev/null 2>&1 || true
  rm -f "/run/systemd/system/$unit"
  systemctl daemon-reload >/dev/null 2>&1 || true
  rm -rf "$tmp"
  rm -f /usr/local/sbin/thttpd
  rm -f /etc/thttpd/thttpd.conf
  rmdir /etc/thttpd 2>/dev/null || true
}
trap cleanup EXIT
id thttpd >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin thttpd
install -m 0755 "$repo/thttpd" /usr/local/sbin/thttpd
install -d -m 0755 /etc/thttpd
chmod 0755 "$tmp"
install -d -m 0755 "$tmp/www"
printf 'HARDENED_STATIC_OK\n' > "$tmp/www/index.html"
chmod 0644 "$tmp/www/index.html"
port=18080
cat > /etc/thttpd/thttpd.conf <<EOF
port=$port
protocol=ipv4
dir=$tmp/www
user=thttpd
chroot=0
php_enabled=0
ddos_enabled=1
vhost=0
keepalive=1
EOF
chmod 0644 /etc/thttpd/thttpd.conf
cp "$repo/thttpd-hardened.service.example" "/run/systemd/system/$unit"
sed -i "s@WorkingDirectory=/var/www@WorkingDirectory=$tmp/www@" "/run/systemd/system/$unit"
# /tmp may be inaccessible due to PrivateTmp, so bind the fixture into the unit's
# namespace using a read-only bind mount.
sed -i "/^PrivateTmp=yes/a BindReadOnlyPaths=$tmp/www" "/run/systemd/system/$unit"
systemctl daemon-reload
systemd-analyze verify "/run/systemd/system/$unit"
systemctl start "$unit"
systemctl is-active --quiet "$unit"
# Verify the kernel-facing systemd sandbox was applied, not just parsed.
[[ "$(systemctl show -P NoNewPrivileges "$unit")" == "yes" ]]
[[ "$(systemctl show -P RestrictNamespaces "$unit")" == "yes" ]]
[[ "$(systemctl show -P ProtectProc "$unit")" == "invisible" ]]
filter="$(systemctl show -P SystemCallFilter "$unit")"
[[ "$filter" == *mount* && "$filter" == *reboot* && "$filter" == *module* ]] || {
  echo "Expected system call filter missing: $filter" >&2
  exit 1
}
python3 - "$port" <<'PY'
import socket,sys,time
port=int(sys.argv[1])
for i in range(50):
    try:
        with socket.create_connection(("127.0.0.1",port),timeout=1) as s:
            s.sendall(b"GET /index.html HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            data=b""
            while True:
                chunk=s.recv(4096)
                if not chunk: break
                data+=chunk
            assert b"200" in data.split(b"\r\n",1)[0],data[:300]
            assert b"HARDENED_STATIC_OK" in data,data[:300]
            break
    except (OSError,AssertionError):
        if i==49: raise
        time.sleep(.1)
PY
systemctl stop "$unit"
echo "Hardened systemd startup, HTTP GET and shutdown passed"
