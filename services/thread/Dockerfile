# Thread node image: OpenThread CLI built for the "simulation" platform
# (the 802.15.4 radio is emulated with UDP multicast) + a Python agent that
# drives the CLI and, for the border node, bridges CoAP <-> MQTT.

ARG PY_IMAGE=python:3.12-slim-bookworm

FROM ${PY_IMAGE} AS build
ARG OT_REF=thread-reference-20250612
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates cmake ninja-build build-essential \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch "${OT_REF}" https://github.com/openthread/openthread.git /ot
WORKDIR /ot
# The CLI CoAP server stores its resource content in a 16-byte buffer, too
# small for a JSON measurement. Enlarge it (documented in the report).
RUN sed -i 's/kMaxBufferSize = 16;/kMaxBufferSize = 128;/' src/cli/cli_coap.hpp \
 && grep -q 'kMaxBufferSize = 128;' src/cli/cli_coap.hpp
RUN cmake -GNinja -S . -B build \
      -DOT_PLATFORM=simulation \
      -DOT_COMPILE_WARNING_AS_ERROR=OFF \
      -DOT_FTD=ON -DOT_MTD=ON -DOT_RCP=OFF \
      -DOT_APP_CLI=ON -DOT_APP_NCP=OFF -DOT_APP_RCP=OFF \
      -DOT_COAP=ON -DOT_COAP_OBSERVE=ON \
      -DOT_COMMISSIONER=ON -DOT_JOINER=ON \
      -DOT_SERVICE=ON -DOT_PING_SENDER=ON -DOT_UPTIME=ON \
 && ninja -C build ot-cli-ftd ot-cli-mtd \
 && cp build/examples/apps/cli/ot-cli-ftd build/examples/apps/cli/ot-cli-mtd /usr/local/bin/

FROM ${PY_IMAGE}
RUN pip install --no-cache-dir paho-mqtt==2.1.0
COPY --from=build /usr/local/bin/ot-cli-ftd /usr/local/bin/ot-cli-mtd /usr/local/bin/
COPY agent/ /app/
# OpenThread settings (dataset, keys, ML-EID) are kept in /data/tmp so a
# restarted node keeps its network credentials and its stable address.
WORKDIR /data
ENTRYPOINT ["python", "-u", "/app/thread_agent.py"]
