#!/bin/sh
# deb: configure [<old version>]. rpm: 1 (install) | 2 (upgrade).
set -e
case "$1" in configure | 1 | 2) ;; *) exit 0 ;; esac
[ -d /var/lib/horizon-agent ] || install -d -o horizon-agent -g horizon-agent -m 0700 /var/lib/horizon-agent
# Root's own: the binary was used before there was a service. Only then, since nobody else could have put a link in it.
if [ "$(stat -c %u /var/lib/horizon-agent)" = 0 ]; then chown -R -P horizon-agent:horizon-agent /var/lib/horizon-agent; fi
if [ -d /run/systemd/system ]; then systemctl daemon-reload; fi
if [ -e /run/horizon-agent.installing ]; then
    rm -f /run/horizon-agent.installing
    systemctl enable horizon-agent.service horizon-agent-update.timer
    if [ -d /run/systemd/system ]; then systemctl start horizon-agent.service horizon-agent-update.timer; fi
    echo "Horizon Bridge Agent: it waits for \`sudo horizon-agent enrol\`."
elif [ -d /run/systemd/system ]; then
    systemctl try-restart horizon-agent.service horizon-agent-update.timer
fi
