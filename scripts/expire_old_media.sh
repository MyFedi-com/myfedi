#!/bin/bash
# Deletes relayed posts past their retention, copies of remote images past the media cap, and video uploads no post came
# of. Scheduled hourly (docker.cron).

source venv/bin/activate
export FLASK_APP=pyfedi.py
flask expire_old_media
