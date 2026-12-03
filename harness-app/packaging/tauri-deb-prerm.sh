#!/bin/sh
set -eu
if [ "${1:-}" = remove ] && [ -w /sys/kernel/security/apparmor/.remove ] &&
   [ -f /etc/apparmor.d/sqwidix-tauri ] && command -v apparmor_parser >/dev/null; then
  apparmor_parser -R /etc/apparmor.d/sqwidix-tauri
fi
