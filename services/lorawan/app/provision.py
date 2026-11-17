"""Automatic ChirpStack provisioning through its gRPC API (idempotent).

1. Log in. First run: default account admin/admin, whose password is then
   replaced by a generated one (requirement: change default accounts).
2. Create (if missing) the tenant, the 2 gateways, the device profile (EU868,
   LoRaWAN 1.0.3, OTAA, class A, JavaScript codec), the application and the
   devices with their own AppKey.
3. Write the application id to /secrets/lorawan_application_id (needed by the
   platform to build the downlink topic).

Run at every start: it updates what exists and creates what is missing.
"""

import os
import sys
import time

import grpc
from chirpstack_api import api, common

SERVER = os.environ.get("CHIRPSTACK_API", "chirpstack:8080")
NODES = os.environ.get("LORAWAN_NODES", "lorawan-node-1,lorawan-node-2,lorawan-node-3").split(",")
GATEWAYS = [g.split("=") for g in os.environ.get(
    "LORAWAN_GATEWAYS", "lorawan-gw-1=0016c001ff100001,lorawan-gw-2=0016c001ff100002").split(",")]
ADMIN_PW_FILE = "/secrets/chirpstack_admin.pw"
TENANT_NAME = "TP IoT URCA"
APP_NAME = "capteurs-exterieurs"
PROFILE_NAME = "TP-THP-01 (EU868, 1.0.3, OTAA, classe A)"
UPLINK_INTERVAL = int(os.environ.get("UPLINK_PERIOD", "30"))

CODEC = r"""
// FPort 2: periodic measurement, FPort 3: answer to a poll (2-byte token first)
// Big-endian: int16 temperature (0.01 °C), uint16 humidity (0.01 %),
//             uint16 pressure (0.1 hPa), uint8 battery (%)
function decodeUplink(input) {
  var b = input.bytes, o = 0, data = {};
  function u16(i) { return (b[i] << 8) | b[i + 1]; }
  function i16(i) { var v = u16(i); return v > 32767 ? v - 65536 : v; }
  if (input.fPort === 3) { data.poll_token = u16(0); o = 2; }
  else if (input.fPort !== 2) { return { errors: ["unknown fPort " + input.fPort] }; }
  if (b.length < o + 7) { return { errors: ["payload too short"] }; }
  data.temperature = i16(o) / 100;
  data.humidity = u16(o + 2) / 100;
  data.pressure = u16(o + 4) / 10;
  data.battery = b[o + 6];
  return { data: data };
}

// Poll command on FPort 10: 0x01 + token
function encodeDownlink(input) {
  var t = input.data.token || 0;
  return { bytes: [1, (t >> 8) & 0xff, t & 0xff], fPort: 10 };
}
"""


def log(msg):
    print(f"[provision] {msg}", flush=True)


def wait_for_server(channel):
    for _ in range(120):
        try:
            grpc.channel_ready_future(channel).result(timeout=2)
            return
        except grpc.FutureTimeoutError:
            log("waiting for ChirpStack API...")
            time.sleep(2)
    sys.exit("ChirpStack API not reachable")


def login(channel) -> list:
    internal = api.InternalServiceStub(channel)
    with open(ADMIN_PW_FILE) as f:
        new_pw = f.read().strip()
    for _ in range(30):
        try:
            jwt = internal.Login(api.LoginRequest(email="admin", password=new_pw)).jwt
            log("logged in with the generated admin password")
            return [("authorization", f"Bearer {jwt}")]
        except grpc.RpcError:
            pass
        try:
            jwt = internal.Login(api.LoginRequest(email="admin", password="admin")).jwt
        except grpc.RpcError as exc:
            log(f"login failed ({exc.code().name}), retrying")
            time.sleep(3)
            continue
        auth = [("authorization", f"Bearer {jwt}")]
        user_id = internal.Profile(_empty(), metadata=auth).user.id
        api.UserServiceStub(channel).UpdatePassword(
            api.UpdateUserPasswordRequest(user_id=user_id, password=new_pw), metadata=auth)
        log("default admin/admin password REPLACED by the generated one")
        return auth
    sys.exit("cannot log in to ChirpStack")


def _empty():
    from google.protobuf import empty_pb2
    return empty_pb2.Empty()


def ensure_tenant(channel, auth) -> str:
    stub = api.TenantServiceStub(channel)
    for t in stub.List(api.ListTenantsRequest(limit=100), metadata=auth).result:
        if t.name == TENANT_NAME:
            return t.id
    tid = stub.Create(api.CreateTenantRequest(tenant=api.Tenant(
        name=TENANT_NAME, description="TP IoT M2 DAS", can_have_gateways=True,
        private_gateways_up=False, private_gateways_down=False)), metadata=auth).id
    log(f"tenant created ({tid})")
    return tid


def ensure_gateways(channel, auth, tenant_id):
    stub = api.GatewayServiceStub(channel)
    for name, eui in GATEWAYS:
        try:
            stub.Get(api.GetGatewayRequest(gateway_id=eui), metadata=auth)
        except grpc.RpcError as exc:
            if exc.code() != grpc.StatusCode.NOT_FOUND:
                raise
            stub.Create(api.CreateGatewayRequest(gateway=api.Gateway(
                gateway_id=eui, name=name, tenant_id=tenant_id, stats_interval=30,
                description="passerelle simulée (Semtech UDP)")), metadata=auth)
            log(f"gateway {name} ({eui}) created")


def ensure_profile(channel, auth, tenant_id) -> str:
    stub = api.DeviceProfileServiceStub(channel)
    profile = api.DeviceProfile(
        tenant_id=tenant_id, name=PROFILE_NAME, region=common.Region.EU868,
        mac_version=common.MacVersion.LORAWAN_1_0_3, reg_params_revision=common.RegParamsRevision.A,
        adr_algorithm_id="default", supports_otaa=True, uplink_interval=UPLINK_INTERVAL,
        device_status_req_interval=0, flush_queue_on_activate=True,
        payload_codec_runtime=api.CodecRuntime.JS, payload_codec_script=CODEC)
    for p in stub.List(api.ListDeviceProfilesRequest(limit=100, tenant_id=tenant_id), metadata=auth).result:
        if p.name == PROFILE_NAME:
            profile.id = p.id
            stub.Update(api.UpdateDeviceProfileRequest(device_profile=profile), metadata=auth)
            return p.id
    pid = stub.Create(api.CreateDeviceProfileRequest(device_profile=profile), metadata=auth).id
    log(f"device profile created ({pid}), codec installed")
    return pid


def ensure_application(channel, auth, tenant_id) -> str:
    stub = api.ApplicationServiceStub(channel)
    for a in stub.List(api.ListApplicationsRequest(limit=100, tenant_id=tenant_id), metadata=auth).result:
        if a.name == APP_NAME:
            return a.id
    aid = stub.Create(api.CreateApplicationRequest(application=api.Application(
        tenant_id=tenant_id, name=APP_NAME, description="capteurs LoRaWAN simulés")), metadata=auth).id
    log(f"application created ({aid})")
    return aid


def ensure_devices(channel, auth, app_id, profile_id):
    stub = api.DeviceServiceStub(channel)
    for name in NODES:
        with open(f"/secrets/{name}.keys") as f:
            k = f.read().strip()
        dev_eui, app_key = k[:16], k[16:48]
        try:
            stub.Get(api.GetDeviceRequest(dev_eui=dev_eui), metadata=auth)
        except grpc.RpcError as exc:
            if exc.code() != grpc.StatusCode.NOT_FOUND:
                raise
            stub.Create(api.CreateDeviceRequest(device=api.Device(
                dev_eui=dev_eui, name=name, application_id=app_id, device_profile_id=profile_id,
                join_eui="0000000000000000", skip_fcnt_check=False)), metadata=auth)
            log(f"device {name} ({dev_eui}) created")
        # LoRaWAN 1.0.x: ChirpStack v4 stores the AppKey in the "nwk_key" field
        keys = api.DeviceKeys(dev_eui=dev_eui, nwk_key=app_key, app_key="00" * 16)
        try:
            stub.UpdateKeys(api.UpdateDeviceKeysRequest(device_keys=keys), metadata=auth)
        except grpc.RpcError as exc:
            if exc.code() != grpc.StatusCode.NOT_FOUND:
                raise
            stub.CreateKeys(api.CreateDeviceKeysRequest(device_keys=keys), metadata=auth)
            log(f"OTAA key set for {name}")


def main():
    channel = grpc.insecure_channel(SERVER)
    wait_for_server(channel)
    auth = login(channel)
    tenant_id = ensure_tenant(channel, auth)
    ensure_gateways(channel, auth, tenant_id)
    profile_id = ensure_profile(channel, auth, tenant_id)
    app_id = ensure_application(channel, auth, tenant_id)
    ensure_devices(channel, auth, app_id, profile_id)
    with open("/secrets/lorawan_application_id", "w") as f:
        f.write(app_id)
    log(f"done: tenant {tenant_id}, application {app_id}, {len(NODES)} devices, {len(GATEWAYS)} gateways")


if __name__ == "__main__":
    main()
