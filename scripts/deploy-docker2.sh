#!/bin/bash
# Updates a Docker install from git and rebuilds it, with the `docker compose` plugin. The site is down while it builds.

export DOCKER_BUILDKIT=1
docker compose down
git pull && docker compose up -d --build
