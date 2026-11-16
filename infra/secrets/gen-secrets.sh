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
for user in admin thread-gw zigbee-gw platform; do
  make "mqtt_${user}.pw" 'A-Za-z0-9' 32
done

ls -l "$DIR"
