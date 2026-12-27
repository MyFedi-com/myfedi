#!/bin/bash
# The daily maintenance jobs, scheduled once a night (docker.cron).

source venv/bin/activate > /dev/null 2>&1
export FLASK_APP=pyfedi.py

# Every step runs even if one fails, but the exit status tells the scheduler that one did. Set after the venv line,
# which fails in the container.
status=0
trap 'status=1' ERR

flask daily-maintenance
flask refresh_discovery
flask sync_discovery
flask evict_video_copies

exit $status
