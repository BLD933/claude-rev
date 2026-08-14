"""Cookie-jar account pool.

Round-robin across several claude.ai sessions with automatic unhealthy
marking: an account that fails with an account-level error (403/429) is
skipped for the rest of the current cycle instead of wedging every request.

Account identity is the jar *path* on the server. The pool re-resolves the
candidate list on every pick, so jars dropped into CLAUDE_REV_JAR_DIR are
picked up without a restart (see config.jar_pool_paths).
"""
import json
import os
import threading

from .config import jar_pool_paths


class JarPool:
    """Thread-safe round-robin over cookie jars with unhealthy tracking."""

    def __init__(self, resolver=jar_pool_paths):
        self._resolver = resolver
        self._lock = threading.Lock()
        self._idx = 0
        self._unhealthy = set()

    def next(self):
        """Return the next candidate jar path (skipping unhealthy accounts)."""
        with self._lock:
            paths = self._resolver()
            candidates = [p for p in paths if p not in self._unhealthy]
            if not candidates:
                self._unhealthy.clear()
                candidates = paths
            if not candidates:
                raise FileNotFoundError("no cookie jars configured")
            path = candidates[self._idx % len(candidates)]
            self._idx += 1
            return path

    def load(self, path):
        """Read and validate a cookie jar. Raises on malformed JSON."""
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"jar {path} is not a JSON object")
        return data

    def mark_unhealthy(self, path):
        with self._lock:
            self._unhealthy.add(path)

    def mark_healthy(self, path):
        with self._lock:
            self._unhealthy.discard(path)

    def status(self):
        with self._lock:
            paths = self._resolver()
            return [{
                "jar": p,
                "exists": os.path.exists(p),
                "healthy": p not in self._unhealthy,
            } for p in paths]
