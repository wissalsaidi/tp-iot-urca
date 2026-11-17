#!/bin/sh
# Loads the generated secrets into the environment, then starts ChirpStack
# (which substitutes $VARIABLES in its configuration files).
set -eu
POSTGRESQL_PASSWORD=$(cat /secrets/postgres_chirpstack.pw)
API_SECRET=$(cat /secrets/chirpstack_api_secret)
MQTT_PASSWORD=$(cat /secrets/mqtt_chirpstack.pw)
export POSTGRESQL_PASSWORD API_SECRET MQTT_PASSWORD
exec /usr/bin/chirpstack -c /etc/chirpstack
