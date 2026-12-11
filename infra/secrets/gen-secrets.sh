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

# Zigbee devices: EUI-64 and install code, as printed on a real device. The
# coordinator (Trust Center) reads them all, like an installer entering the
# install codes; each device only uses its own. The network key is NOT here:
# the Trust Center generates it and sends it encrypted to each device.
for dev in zigbee-router-1 zigbee-sed-1 zigbee-sed-2; do
  f="$DIR/zigbee_${dev}.dev"
  if [ ! -s "$f" ]; then
    printf 'ieee=00124b%s\ninstall_code=%s\n' "$(openssl rand -hex 5)" "$(openssl rand -hex 16)" > "$f"
    echo "generated zigbee_${dev}.dev"
  fi
done
rm -f "$DIR/zigbee_network_key"  # older versions: pre-shared network key

# MQTT over TLS: a private CA signs the broker certificate (name "mosquitto").
# The CA private key is destroyed right after: no other certificate can be issued.
if [ ! -s "$DIR/mqtt_ca.crt" ] || [ ! -s "$DIR/mqtt_broker.crt" ] || [ ! -s "$DIR/mqtt_broker.key" ]; then
  T=$(mktemp -d)
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 825 \
    -subj "/O=TP IoT URCA/CN=TP IoT MQTT CA" -keyout "$T/ca.key" -out "$DIR/mqtt_ca.crt" \
    -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
    -subj "/O=TP IoT URCA/CN=mosquitto" -keyout "$DIR/mqtt_broker.key" -out "$T/broker.csr" 2>/dev/null
  printf '%s\n' "basicConstraints=critical,CA:FALSE" "keyUsage=critical,digitalSignature" \
    "extendedKeyUsage=serverAuth" "subjectAltName=DNS:mosquitto" \
    "subjectKeyIdentifier=hash" "authorityKeyIdentifier=keyid" > "$T/ext"
  openssl x509 -req -in "$T/broker.csr" -CA "$DIR/mqtt_ca.crt" -CAkey "$T/ca.key" -CAcreateserial \
    -days 825 -extfile "$T/ext" -out "$DIR/mqtt_broker.crt" 2>/dev/null
  rm -rf "$T"
  echo "generated MQTT TLS certificates (CA key destroyed)"
fi
# The CA certificate is public: every MQTT client checks the broker with it
chmod 644 "$DIR/mqtt_ca.crt" "$DIR/mqtt_broker.crt"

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
