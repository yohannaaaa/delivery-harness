# Delivery harness: the front door (Factory contract v1) on $PORT.
# Build for the sandbox:  docker buildx build --platform linux/amd64 -t delivery-harness .
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates openssl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY harness/ harness/
COPY holdout/ holdout/
COPY scripts/ scripts/
COPY README.md ./
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    HARNESS_ENV_FILE=/nonexistent.env
# no keys, no .env, no personal credentials inside the image:
# models, budget, git remote and work folder all come from SIMHOURS_* variables at run time
RUN git config --global user.name "delivery-harness[bot]" \
    && git config --global user.email "delivery-harness@users.noreply.github.com" \
    && git config --global init.defaultBranch main
EXPOSE 8080
ENTRYPOINT ["python", "-m", "harness.server"]
