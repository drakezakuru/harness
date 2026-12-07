#!/bin/sh
set -eu
if [ "${1:-}" = remove ]; then
  if [ -r /etc/apparmor.d/abi/4.0 ] &&
     [ -f /etc/apparmor.d/sqwidix-tauri ] &&
     [ -w /sys/kernel/security/apparmor/.remove ] &&
     [ -r /sys/kernel/security/apparmor/profiles ] &&
     grep -Eq '^sqwidix-tauri[[:space:]]' /sys/kernel/security/apparmor/profiles &&
     command -v apparmor_parser >/dev/null; then
    apparmor_parser -R /etc/apparmor.d/sqwidix-tauri
  fi
  rm -f /etc/apparmor.d/sqwidix-tauri
fi
