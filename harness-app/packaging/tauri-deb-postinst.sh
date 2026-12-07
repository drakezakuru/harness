#!/bin/sh
set -eu
if [ "${1:-}" = configure ] && [ -r /etc/apparmor.d/abi/4.0 ] &&
   [ -r /usr/share/sqwidix/sqwidix-tauri.apparmor ]; then
  install -m 0644 /usr/share/sqwidix/sqwidix-tauri.apparmor /etc/apparmor.d/sqwidix-tauri
  if [ -r /sys/module/apparmor/parameters/enabled ] &&
     grep -qx 'Y' /sys/module/apparmor/parameters/enabled &&
     [ -w /sys/kernel/security/apparmor/.load ] &&
     command -v apparmor_parser >/dev/null; then
    apparmor_parser -r /etc/apparmor.d/sqwidix-tauri
  fi
fi
