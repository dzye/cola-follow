import hashlib
import secrets
import time
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .db import Database


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def fail(status, code, message):
    raise HTTPException(status, detail={"code": code, "message": message})


def now():
    return int(time.time())


def station_key(instance, info_hash, added, site, release):
    # A re-added torrent, different downloader or different release needs new evidence.
    if not all((instance, info_hash, added, site, release)):
        return None
    return digest(repr((instance, info_hash.lower(), added, site, str(release))))


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def token():
    return secrets.token_urlsafe(32)


def database(request: Request):
    return request.app.state.store


Store = Annotated[Database, Depends(database)]


def page(db, query, params, order, number, size):
    total = db.execute("SELECT COUNT(*) FROM (" + query + ")", params).fetchone()[0]
    rows = db.execute(
        query + " ORDER BY " + order + " LIMIT ? OFFSET ?",
        (*params, size, (number - 1) * size),
    )
    return {
        "items": [dict(row) for row in rows],
        "total": total,
        "nextPage": number + 1 if number * size < total else None,
        "asOf": now(),
        "coverage": "local",
    }
