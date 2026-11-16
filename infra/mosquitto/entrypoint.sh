#!/bin/sh
# Builds the Mosquitto password file from the generated secrets, then starts
# the broker. Each /secrets/mqtt_<user>.pw file becomes one account.
set -eu
CONF=/mosquitto/config
PW=$CONF/passwd

rm -f "$PW"
touch "$PW"
for f in /secrets/mqtt_*.pw; do
  user=$(basename "$f" .pw)
  user=${user#mqtt_}
  mosquitto_passwd -b "$PW" "$user" "$(cat "$f")"
done
cp /config-src/acl "$CONF/acl"
chown mosquitto:mosquitto "$PW" "$CONF/acl" /mosquitto/data
chmod 0700 "$PW" "$CONF/acl"

exec mosquitto -c /config-src/mosquitto.conf
