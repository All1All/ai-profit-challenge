# Agent sandbox image: tools an agent may need to build products, nothing more.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates nodejs npm \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pandas openpyxl xlsxwriter matplotlib requests pytest \
 && useradd --uid 10001 --create-home --shell /usr/sbin/nologin agent \
 && mkdir /workspace && chown agent:agent /workspace
USER 10001:10001
WORKDIR /workspace
CMD ["sleep", "infinity"]
