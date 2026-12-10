import os
from pathlib import Path

import uvicorn
from dotenv import load_dotenv


def main():
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from . import operations
    from .migrate_pg import migrate
    legacy = Path(os.getenv("DATA_DIR", str(Path(__file__).resolve().parent.parent / "data"))) / "repopilot.db"
    if not os.getenv("PUBLIC_ORIGIN") and legacy.is_file():
        try:
            result = migrate(legacy)
        except Exception as exc:
            operations.event("migration.finished", outcome="failed", reason_code=type(exc).__name__)
            raise
        if result is not None:
            operations.event("migration.finished", outcome="success")
    from .server import create_app
    # One worker preserves the local MVP's global import/chat operation lock.
    try:
        app = create_app()
    except Exception as exc:
        operations.event("service.start_failed", outcome="failed", reason_code=type(exc).__name__)
        raise
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "3211")),
                workers=1, access_log=False, proxy_headers=False, timeout_graceful_shutdown=10)


if __name__ == "__main__":
    main()
