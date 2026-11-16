FROM python:3.12-slim-bookworm
RUN pip install --no-cache-dir paho-mqtt==2.1.0 cryptography==43.0.3
COPY app/ /app/
WORKDIR /app
# ROLE = coordinator | node
ENV ROLE=node
CMD ["sh", "-c", "exec python -u /app/${ROLE}.py"]
