#!/bin/sh
set -eu
if [ "${1:-}" = configure ] && [ -r /sys/module/apparmor/parameters/enabled ] &&
   grep -qx 'Y' /sys/module/apparmor/parameters/enabled &&
   [ -w /sys/kernel/security/apparmor/.load ] && command -v apparmor_parser >/dev/null; then
  apparmor_parser -r /etc/apparmor.d/sqwidix-tauri
fi
