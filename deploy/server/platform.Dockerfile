# Platform image: Control API and worker. Build from the repository root:
#   docker build -f deploy/server/platform.Dockerfile -t apc-platform .
FROM docker:29-cli AS dockercli

FROM python:3.12-slim
# The worker drives agent sandboxes with the Docker CLI, through a restricted socket proxy.
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
RUN useradd --uid 10010 --create-home --shell /usr/sbin/nologin apc
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src ./src
COPY config ./config
COPY db ./db
COPY scripts ./scripts
COPY deploy/proxy ./deploy/proxy
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1
USER 10010
CMD ["uvicorn", "apc.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
