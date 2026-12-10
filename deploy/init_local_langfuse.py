"""Provision local-only Langfuse credentials and connect RepoPilot's Docker services."""
from pathlib import Path
from secrets import token_hex

ROOT = Path(__file__).resolve().parents[1]


def configure(root: Path) -> None:
    """Preserve existing credentials on reruns and update only Langfuse settings in .env."""
    credentials = root / ".env.langfuse"
    if not credentials.exists():
        keys = ("DB_PASSWORD", "SALT", "ENCRYPTION_KEY", "CH_PASSWORD", "REDIS_PASSWORD",
                "OBJECT_PASSWORD", "AUTH_SECRET", "LOGIN_PASSWORD", "PUBLIC_KEY", "SECRET_KEY")
        with credentials.open("x", encoding="utf-8") as f:
            for key in keys:
                prefix = {"PUBLIC_KEY": "pk-lf-", "SECRET_KEY": "sk-lf-"}.get(key, "")
                f.write(f"LF_{key}={prefix}{token_hex(32)}\n")
    secrets = dict(line.split("=", 1) for line in credentials.read_text().splitlines() if "=" in line)
    settings = {"LANGFUSE_BASE_URL": "http://langfuse-web:3000", "LANGFUSE_PROJECT_ID": "repopilot",
                "LANGFUSE_SECRET_KEY": secrets["LF_SECRET_KEY"], "LANGFUSE_CAPTURE_CONTENT": "true"}
    env = root / ".env"
    content = env.read_text(encoding="utf-8-sig") if env.exists() else ""
    lines = [line for line in content.splitlines() if line.partition("=")[0].strip() not in settings]
    lines.extend(f"{key}={value}" for key, value in settings.items())
    updated = "\n".join(lines) + "\n"
    if updated != content:
        env.write_text(updated, encoding="utf-8")


if __name__ == "__main__":
    configure(ROOT)
