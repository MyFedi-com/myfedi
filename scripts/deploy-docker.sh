#!/bin/bash
# Updates a Docker install from git and rebuilds it, with the old standalone `docker-compose` command. The site is down
# while it builds. For the `docker compose` plugin use deploy-docker2.sh.

export DOCKER_BUILDKIT=1
docker-compose down
git pull && docker-compose up -d --build
