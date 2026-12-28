#!/bin/sh
# deb: remove | upgrade <new version>. rpm: 0 (removal) | 1 (upgrade).
set -e
case "$1" in
remove | 0)
    if [ -d /run/systemd/system ]; then
        systemctl disable --now horizon-agent.service horizon-agent-update.timer
        systemctl stop horizon-agent-update.service
    else
        systemctl disable horizon-agent.service horizon-agent-update.timer
    fi
    ;;
esac
