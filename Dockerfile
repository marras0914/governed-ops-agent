# The agent's image: the package, its Postgres extras and the test tools. Week 4 adds the API on top.
FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir -e ".[postgres,dev]"
COPY tests ./tests
ENTRYPOINT ["python", "-m", "opsagent"]
