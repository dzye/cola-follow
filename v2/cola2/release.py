"""Production-only invariants. Do not query external systems at preflight."""

import os
from pathlib import Path

from .connections import cipher
from .db import Unavailable


class NoSandbox:
    def confirmed(self, op):
        return False

    def add(self, op):
        raise Unavailable("SAMPLE_DISABLED")


def validate(store, hub):
    cipher(store)
    root = Path(os.getenv("COLA2_BROWSE_ROOT", ""))
    if (
        not root.is_absolute()
        or root.resolve() != root
        or not root.is_dir()
        or root == Path("/")
        or not os.access(root, os.R_OK | os.X_OK)
        or hub.qb is None
        or not hub.sites
        or not hub.instance
        or hub.path != os.getenv("COLA2_BROWSE_QB_ROOT")
        or not os.environ.get("COLA2_CONNECTORS_FILE")
        or store.root.stat().st_mode & 0o077
    ):
        raise Unavailable("PRODUCTION_CONFIG")
    with store.transaction() as db:
        if db.execute(
            "SELECT 1 FROM sites WHERE adapter='sample' UNION ALL SELECT 1 FROM operations WHERE client='sandbox-v1' LIMIT 1"
        ).fetchone():
            raise Unavailable("SAMPLE_DISABLED")
