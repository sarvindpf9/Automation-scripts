#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  master)            systemctl --no-block start vmagent vmalert ;;
  backup|fault|stop) systemctl --no-block stop vmagent vmalert ;;
  *) echo "usage: $0 master|backup|fault|stop" >&2; exit 1 ;;
esac
