# The agent's image (CLI, API, watcher, bot): the package with Postgres, the API, the cloud fallback clients, the
# test tools and the eval tools.
FROM python:3.12-slim
# git, for code context (src/opsagent/sources.py): read-only mirrors of the images' repositories
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir -e ".[postgres,api,cloud,dev,evals,teamsbot]"
COPY tests ./tests
ENTRYPOINT ["python", "-m", "opsagent"]
