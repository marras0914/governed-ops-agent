# The agent's image (CLI, API, watcher, bot): the package with Postgres, the API, the cloud fallback clients, the
# test tools and the eval tools.
FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir -e ".[postgres,api,cloud,dev,evals]"
COPY tests ./tests
ENTRYPOINT ["python", "-m", "opsagent"]
