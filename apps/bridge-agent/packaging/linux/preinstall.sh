#!/bin/sh
# deb: install [<old version>] | upgrade <old version>. rpm: 1 (install) | 2 (upgrade).
set -e
getent passwd horizon-agent >/dev/null || useradd --system --user-group --no-create-home \
    --home-dir /var/lib/horizon-agent --shell /usr/sbin/nologin horizon-agent
# Only an installation turns the units on: an upgrade leaves them as the administrator did.
case "$1" in install | 1) touch /run/horizon-agent.installing ;; esac
