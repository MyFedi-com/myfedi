#!/bin/bash
# Runs `flask send-queue`. Scheduled every minute (docker.cron).

source venv/bin/activate > /dev/null 2>&1
export FLASK_APP=pyfedi.py
flask send-queue
