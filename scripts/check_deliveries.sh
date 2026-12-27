#!/bin/bash
# Runs `flask check-deliveries`, which tells the admins when other servers refuse our deliveries. Scheduled every 15
# minutes (docker.cron). The venv line fails harmlessly in the container, which has no such venv.

source venv/bin/activate > /dev/null 2>&1
export FLASK_APP=pyfedi.py
flask check-deliveries
