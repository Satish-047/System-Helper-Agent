"""Create or update the local SQLite database for System Helper."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from store import prepare


def main() -> int:
    info = prepare()
    info["python"] = sys.version.split()[0]
    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
