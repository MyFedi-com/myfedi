#!/bin/bash
# Creates the directories compose.yaml mounts, owned by the user who runs this. Run it once, before the first start.

USER_NAME=$(whoami)
USER_GROUP=$(id -gn "$USER_NAME")

DIRS=("pgdata" "media" "logs" "tmp")

for DIR in "${DIRS[@]}"; do
    sudo mkdir -p "$DIR"
    sudo chown -R "$USER_NAME:$USER_GROUP" "./$DIR"
done
