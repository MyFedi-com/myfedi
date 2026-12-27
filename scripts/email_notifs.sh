#!/bin/bash
# The half-hourly jobs (docker.cron): mail for missed notifications, bounced mail and old activities.

source venv/bin/activate > /dev/null 2>&1
export FLASK_APP=pyfedi.py

# Every step runs even if one fails, but the exit status tells the scheduler that one did. Set after the venv line,
# which fails in the container.
status=0
trap 'status=1' ERR

flask send_missed_notifs
flask process_email_bounces
flask clean_up_old_activities

exit $status
