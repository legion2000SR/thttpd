#!/bin/sh
# Portable Linux installer. Service integration is optional; nothing is started.
set -eu
usage() {
  cat <<'HELP'
Usage: sudo ./install-easy.sh [--no-systemd|--systemd] [--help]
  --no-systemd   Install binary, configuration and web root only.
  --systemd      Require systemd and install the included unit.
  (default)      Install systemd unit only if systemd is running.
The installer never starts or enables the daemon and preserves existing config.
HELP
}
mode=auto
for arg in "$@"; do
  case "$arg" in
    --no-systemd) mode=none ;;
    --systemd) mode=systemd ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done
if [ "$(id -u)" -ne 0 ]; then echo 'Run as root: sudo ./install-easy.sh' >&2; exit 1; fi
if [ ! -x ./thttpd ]; then echo 'Build first: ./configure && make' >&2; exit 1; fi
if [ ! -f ./thttpd.conf ]; then echo 'Missing source thttpd.conf' >&2; exit 1; fi
if ! id thttpd >/dev/null 2>&1; then
  if command -v useradd >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /usr/sbin/nologin thttpd
  elif command -v adduser >/dev/null 2>&1; then
    adduser --system --no-create-home --disabled-login thttpd
  else
    echo 'Create a non-root thttpd user first (useradd/adduser unavailable).' >&2
    exit 1
  fi
fi
install -d -m 0755 /etc/thttpd /var/www/thttpd /usr/local/sbin
install -m 0755 ./thttpd /usr/local/sbin/thttpd
if [ ! -e /etc/thttpd/thttpd.conf ]; then
  sed -e 's/^port=.*/port=8080/' \
      -e 's/^protocol=.*/protocol=ipv4/' \
      -e 's/^dir=.*/dir=\/var\/www\/thttpd/' \
      -e 's/^user=.*/user=thttpd/' \
      -e 's/^chroot=.*/chroot=0/' \
      -e 's/^php_enabled=.*/php_enabled=0/' \
      ./thttpd.conf > /etc/thttpd/thttpd.conf
  chmod 0644 /etc/thttpd/thttpd.conf
else
  echo 'Existing /etc/thttpd/thttpd.conf preserved.'
fi
if [ ! -e /var/www/thttpd/index.html ]; then
  printf '%s\n' '<h1>thttpd installed</h1>' > /var/www/thttpd/index.html
fi
if [ "$mode" = systemd ] || { [ "$mode" = auto ] && command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; }; then
  if ! command -v systemctl >/dev/null 2>&1 || [ ! -d /run/systemd/system ]; then
    echo 'Requested --systemd, but systemd is not running.' >&2
    exit 1
  fi
  install -d -m 0755 /etc/systemd/system
  install -m 0644 ./thttpd.service /etc/systemd/system/thttpd.service
  systemctl daemon-reload
  echo 'systemd unit installed (not enabled or started).'
  echo 'To start: systemctl enable --now thttpd'
else
  echo 'No systemd service installed; manual and other init systems are supported.'
  echo 'To start in foreground: su -s /bin/sh thttpd -c "/usr/local/sbin/thttpd -C /etc/thttpd/thttpd.conf -D"'
  echo 'To start in background: su -s /bin/sh thttpd -c "/usr/local/sbin/thttpd -C /etc/thttpd/thttpd.conf"'
fi
echo 'Validate: su -s /bin/sh thttpd -c "/usr/local/sbin/thttpd -C /etc/thttpd/thttpd.conf --check-config"'
