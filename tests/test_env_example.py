""".env.example is in a public repo: names only, never values. Real settings go in .env (gitignored).

Only these defaults may have a value, and only this exact one. The same rule runs before every commit in
.githooks/pre-commit (git config core.hooksPath .githooks); this test is the backstop in CI."""

import re
from pathlib import Path

ALLOWED = {
    "POSTGRES_DB": "opsagent",
    "POSTGRES_USER": "opsagent",
    "BEDROCK_MODEL": "global.moonshotai.kimi-k3.1",
    "ANTHROPIC_MODEL": "claude-haiku-4-5",
    "LANGSMITH_PROJECT": "governed-ops-agent",
}


def test_env_example_holds_names_not_values():
    text = (Path(__file__).parent.parent / ".env.example").read_text(encoding="utf-8")
    filled = []
    for n, line in enumerate(text.splitlines(), 1):
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", line)
        if m and m.group(2).strip() and ALLOWED.get(m.group(1)) != m.group(2).strip():
            filled.append(f"line {n}: {m.group(1)}")  # the name only: never echo a value that may be a secret
    assert not filled, f".env.example must not hold values (they go in .env): {', '.join(filled)}"
