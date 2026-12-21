#!/bin/sh
# The runner's job-started hook (GitHub accepts only .sh and .ps1 here): it runs before a job's containers and steps.
exec /usr/bin/python3 -I /opt/horizon/job_guard.py
