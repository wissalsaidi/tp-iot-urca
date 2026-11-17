FROM python:3.12-slim-bookworm
RUN pip install --no-cache-dir cryptography==43.0.3 chirpstack-api==4.19.0 grpcio==1.82.1
COPY app/ /app/
WORKDIR /app
# ROLE = node | gateway | provision
ENV ROLE=node
CMD ["sh", "-c", "exec python -u /app/${ROLE}.py"]
