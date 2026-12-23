"""Usage: python -m soteria [serve | reset-password]"""

import os
import sys
import time
from pathlib import Path

from .db import DB


def main() -> int:
    if hasattr(time, "tzset"):
        time.tzset()
    config = Path(os.environ.get("SOTERIA_CONFIG_DIR", "/config"))
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if command == "reset-password":
        db = DB(config / "soteria.db")
        db.run("DELETE FROM settings WHERE key = 'password'")
        db.run("DELETE FROM sessions")
        print("The password is cleared. Open Soteria in a browser to set a new one.")
        return 0
    if command != "serve":
        print(__doc__)
        return 2

    import uvicorn

    from .engine import App
    from .server import create

    os.umask(0o027)
    uvicorn.run(
        create(App(config)), host="0.0.0.0", port=int(os.environ.get("SOTERIA_PORT", 8484)),
        log_level="warning", access_log=False, server_header=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
