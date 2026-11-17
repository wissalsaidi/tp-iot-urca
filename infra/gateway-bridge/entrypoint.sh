#!/bin/sh
set -eu
INTEGRATION__MQTT__AUTH__GENERIC__PASSWORD=$(cat /secrets/mqtt_gw-bridge.pw)
export INTEGRATION__MQTT__AUTH__GENERIC__PASSWORD
exec /usr/bin/chirpstack-gateway-bridge -c /etc/chirpstack-gateway-bridge/chirpstack-gateway-bridge.toml
