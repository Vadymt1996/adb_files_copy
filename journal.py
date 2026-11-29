import os
import threading
from datetime import datetime

DEFAULT_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "operations.log")


class Journal:
    """Дописує по одному рядку на кожну дію з файлами. Помилка запису не зупиняє операцію."""

    def __init__(self, path=DEFAULT_LOG_PATH):
        self.path = path
        self._lock = threading.Lock()

    def record(self, action, source, destination="", result="ok", detail=""):
        fields = [datetime.now().strftime("%Y-%m-%d %H:%M:%S"), action, source, destination, result, detail]
        line = "\t".join(str(v).replace("\t", " ").replace("\r", " ").replace("\n", " ") for v in fields)
        try:
            with self._lock, open(self.path, "a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
        except OSError:
            pass


class NullJournal:
    def record(self, *args, **kwargs):
        pass
