#!/bin/bash
# Deletes media files no record names. Scheduled weekly (docker.cron).

source venv/bin/activate
export FLASK_APP=pyfedi.py
flask remove_orphan_files
