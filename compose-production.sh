#!/bin/sh
cd /opt/team-manage-refresh-json-ui
exec docker-compose -p team-manage-production "$@"
