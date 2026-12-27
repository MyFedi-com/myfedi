#!/bin/bash
# The weekly maintenance jobs, for a host that schedules this file; docker.cron runs remove_orphan_files.sh instead.

source venv/bin/activate > /dev/null 2>&1
export FLASK_APP=pyfedi.py
flask remove_orphan_files
