"""Small health helpers: tell the owner once when something keeps failing (and when it recovers), and let Docker check that a
container is still alive through a heartbeat file."""
import os
import sys
import time
from pathlib import Path


class Health:
    """Tracks named things. record() returns a message to send, or None when there is nothing new to say."""

    def __init__(self, threshold: int = 2):
        self.threshold = threshold
        self._bad: dict[str, int] = {}
        self._reported: set[str] = set()

    def record(self, name: str, problem: str | None) -> str | None:
        if problem is None:
            self._bad.pop(name, None)
            if name in self._reported:
                self._reported.discard(name)
                return f"✅ {name} is working again."
            return None
        self._bad[name] = self._bad.get(name, 0) + 1
        if self._bad[name] >= self.threshold and name not in self._reported:
            self._reported.add(name)
            return f"⚠️ {name}: {problem}"
        return None

    def not_delivered(self, name: str) -> None:
        """The last warning did not arrive: say it again next time."""
        self._reported.discard(name)


def beat(data_dir: Path | str, name: str) -> None:
    path = Path(data_dir) / f"heartbeat-{name}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def heartbeat_is_fresh(data_dir: Path | str, name: str, max_age_seconds: float) -> bool:
    path = Path(data_dir) / f"heartbeat-{name}"
    return path.exists() and time.time() - path.stat().st_mtime <= max_age_seconds


if __name__ == "__main__":  # docker healthcheck: python -m jobpipe.health check <name> <max age in seconds>
    if len(sys.argv) == 4 and sys.argv[1] == "check":
        sys.exit(0 if heartbeat_is_fresh(os.environ.get("DATA_DIR", "/data"), sys.argv[2], float(sys.argv[3])) else 1)
    sys.exit(2)
