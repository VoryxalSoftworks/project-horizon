#!/bin/sh
# deb: remove | purge | upgrade <new version>. rpm: 0 (removal) | 1 (upgrade).
set -e
case "$1" in
remove | 0)
    rm -rf /usr/libexec/horizon-agent # an update leaves the binary before it there
    if [ -d /run/systemd/system ]; then systemctl daemon-reload; fi
    if [ -d /var/lib/horizon-agent ]; then
        echo "Horizon Bridge Agent: /var/lib/horizon-agent stays. It holds the agent's key, passwords and customer data."
    fi
    ;;
purge) rm -rf /var/lib/horizon-agent ;;
esac
