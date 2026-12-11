#!/bin/sh
# Builds the Mosquitto password file from the generated secrets, then starts
# the broker. Each /secrets/mqtt_<user>.pw file becomes one account.
# A background watcher reloads the accounts (SIGHUP) when the secrets change,
# e.g. when a new component is added: no manual broker restart is needed.
set -eu
CONF=/mosquitto/config
PW=$CONF/passwd

build_accounts() {
  rm -f "$PW.new"
  touch "$PW.new"
  for f in /secrets/mqtt_*.pw; do
    user=$(basename "$f" .pw)
    user=${user#mqtt_}
    mosquitto_passwd -b "$PW.new" "$user" "$(cat "$f")"
  done
  cp /config-src/acl "$CONF/acl.new"
  chown mosquitto:mosquitto "$PW.new" "$CONF/acl.new"
  chmod 0700 "$PW.new" "$CONF/acl.new"
  mv "$PW.new" "$PW"
  mv "$CONF/acl.new" "$CONF/acl"
}

fingerprint() {
  cat /secrets/mqtt_*.pw /config-src/acl 2>/dev/null | md5sum
}

build_accounts
chown mosquitto:mosquitto /mosquitto/data

# TLS: the broker key must be readable by the mosquitto user only
mkdir -p "$CONF/tls"
cp /secrets/mqtt_ca.crt "$CONF/tls/ca.crt"
cp /secrets/mqtt_broker.crt "$CONF/tls/broker.crt"
cp /secrets/mqtt_broker.key "$CONF/tls/broker.key"
chown -R mosquitto:mosquitto "$CONF/tls"
chmod 0600 "$CONF/tls/broker.key"

(
  last=$(fingerprint)
  while sleep 10; do
    now=$(fingerprint)
    if [ "$now" != "$last" ]; then
      echo "secrets or ACL changed: reloading accounts"
      build_accounts && kill -HUP 1
      last=$now
    fi
  done
) &

exec mosquitto -c /config-src/mosquitto.conf
