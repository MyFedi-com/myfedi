#!/bin/bash
# Pulls the code and restarts the web service alone, for a change with no migration, no new requirement and no Celery
# task.
date > updated.txt

git pull
sudo systemctl restart pyfedi.service
