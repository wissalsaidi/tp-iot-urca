#!/bin/sh
# Generates every secret on first start, into the "secrets" Docker volume.
# Nothing secret is stored in the Git repository, and no manual step is
# needed: existing secrets are kept, so restarts reuse the same values.
set -eu
umask 077
DIR=/secrets

# make <file> <charset> <length>
make() {
  if [ ! -s "$DIR/$1" ]; then
    tr -dc "$2" </dev/urandom | head -c "$3" > "$DIR/$1"
    echo "generated $1"
  fi
}

# Thread joiner PSKd: uppercase alphanumerics without I, O, Q, Z (spec rule)
make thread_pskd 'ABCDEFGHJKLMNPRSTUVWXY0-9' 12

# Zigbee network key (AES-128, 32 hex digits), pre-installed in every device
make zigbee_network_key '0-9a-f' 32

# One MQTT account per component (file name = mqtt_<user>.pw)
for user in admin thread-gw zigbee-gw platform chirpstack gw-bridge; do
  make "mqtt_${user}.pw" 'A-Za-z0-9' 32
done

# ChirpStack: database password, token signing secret, admin password
# (replaces the default admin/admin, set through the API by lorawan-provision)
make postgres_chirpstack.pw 'A-Za-z0-9' 32
make chirpstack_api_secret 'A-Za-z0-9' 48
make chirpstack_admin.pw 'A-Za-z0-9' 24

# Platform database password
make postgres_platform.pw 'A-Za-z0-9' 32

# LoRaWAN devices: DevEUI (16 hex) + AppKey (32 hex), one key per device
for node in lorawan-node-1 lorawan-node-2 lorawan-node-3; do
  make "${node}.keys" '0-9a-f' 48
done

# ChirpStack and its gateway bridge run as "nobody" (uid 65534)
chown 65534:65534 "$DIR/postgres_chirpstack.pw" "$DIR/chirpstack_api_secret" \
  "$DIR/mqtt_chirpstack.pw" "$DIR/mqtt_gw-bridge.pw"

# The platform runs as uid 10001
chown 10001:10001 "$DIR/postgres_platform.pw" "$DIR/mqtt_platform.pw"

ls -l "$DIR"
