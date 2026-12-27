"""Small durable FIFO queue for MicroPython RFID readers."""
import os
import time
import ujson
from ubinascii import hexlify

# The clock restarts with the Pico, so waits are only measured within one boot.
BOOT_ID = hexlify(os.urandom(4)).decode()


class OfflineQueue:
    def __init__(self, path="swipe_queue.json", max_items=100):
        self.path = path
        self.max_items = max_items

    def _load(self):
        try:
            with open(self.path, "r") as file:
                return ujson.load(file)
        except Exception:
            return []

    def _save(self, items):
        temp = self.path + ".tmp"
        with open(temp, "w") as file:
            ujson.dump(items, file)
        try:
            os.remove(self.path)
        except OSError:
            pass
        os.rename(temp, self.path)

    def add(self, event):
        items = self._load()
        item = dict(event)
        item["_queued_at"] = time.time()
        item["_boot"] = BOOT_ID
        items.append(item)
        # Keep newest events if flash storage is exhausted.
        self._save(items[-self.max_items:])
        return len(items[-self.max_items:])

    def peek(self):
        """Return the oldest event, with how long it has waited if known."""
        items = self._load()
        if not items:
            return None
        event = dict(items[0])
        queued_at = event.pop("_queued_at", None)
        boot = event.pop("_boot", None)
        if queued_at is not None and boot == BOOT_ID:
            event["queued_seconds"] = max(0, int(time.time() - queued_at))
        return event

    def remove_first(self):
        items = self._load()
        if items:
            self._save(items[1:])

    def __len__(self):
        return len(self._load())
