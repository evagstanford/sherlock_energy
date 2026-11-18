"""Where sign-in state lives between requests.

Cloud Run runs several instances and restarts them often, so anything that
must survive from one request to the next goes here, never in memory:

  client:<id>        registered MCP clients (no expiry)
  login:<id>         a sign-in in progress (consent page -> Google -> back)
  code:<hash>        our one-time authorization codes
  rt:<hash>          refresh tokens; after use, replaced by a "used" marker
                     (a used code or token coming back = someone copied it)
  session:<id>       one Google sign-in; all its tokens die with it

Secrets (codes, refresh tokens) are stored under their SHA-256, so a copy of
the database cannot be replayed. Access tokens are never stored: they are
signed JWTs checked by signature alone.

`take` (read+delete) and `swap` (read+replace) are single transactions, so a
code or refresh token works once even if two instances receive it at once.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any, Protocol


def hashed(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class Store(Protocol):
    async def put(self, key: str, value: dict[str, Any], ttl: float | None) -> None: ...
    async def get(self, key: str) -> dict[str, Any] | None: ...
    async def take(self, key: str) -> dict[str, Any] | None:
        """Atomically return and delete. None if missing or expired."""
        ...
    async def swap(self, key: str, value: dict[str, Any], ttl: float | None) -> dict[str, Any] | None:
        """Atomically replace and return the old value. None (and no write) if missing or expired."""
        ...
    async def delete(self, key: str) -> None: ...


class MemoryStore:
    """One process only. For tests and local runs; NOT for Cloud Run."""

    def __init__(self, clock=time.time) -> None:
        self._data: dict[str, tuple[dict[str, Any], float | None]] = {}
        self._clock = clock

    def _live(self, key: str) -> dict[str, Any] | None:
        item = self._data.get(key)
        if item is None:
            return None
        value, expires = item
        if expires is not None and expires <= self._clock():
            self._data.pop(key, None)
            return None
        return value

    async def put(self, key, value, ttl):
        self._data[key] = (dict(value), None if ttl is None else self._clock() + ttl)

    async def get(self, key):
        v = self._live(key)
        return dict(v) if v is not None else None

    async def take(self, key):
        v = self._live(key)
        self._data.pop(key, None)
        return v

    async def swap(self, key, value, ttl):
        old = self._live(key)
        if old is None:
            return None
        await self.put(key, value, ttl)
        return old

    async def delete(self, key):
        self._data.pop(key, None)


class FirestoreStore:
    """Google Cloud Firestore (native mode). One document per key.

    Setup, once per project:
      gcloud firestore databases create --location=<region>
      gcloud firestore fields ttls update expires_at \\
          --collection-group=<collection> --enable-ttl
    The TTL policy only cleans up (Google deletes within ~24 h of expiry);
    expiry is also checked on every read here, so expired items never work.

    The Cloud Run service account needs roles/datastore.user.
    Requires: pip install google-cloud-firestore
    """

    def __init__(self, collection: str = "oauth", client=None) -> None:
        if client is None:
            from google.cloud import firestore  # optional dependency
            client = firestore.AsyncClient()
        self._db = client
        self._col = client.collection(collection)

    @staticmethod
    def _doc_id(key: str) -> str:
        return key.replace("/", "_")   # '/' is the only character Firestore forbids

    @staticmethod
    def _expired(doc: dict[str, Any]) -> bool:
        exp = doc.get("expires_at")
        return exp is not None and exp.timestamp() <= time.time()

    async def put(self, key, value, ttl):
        from datetime import datetime, timezone
        doc = {"v": value}
        if ttl is not None:
            doc["expires_at"] = datetime.fromtimestamp(time.time() + ttl, tz=timezone.utc)
        await self._col.document(self._doc_id(key)).set(doc)

    async def get(self, key):
        snap = await self._col.document(self._doc_id(key)).get()
        if not snap.exists:
            return None
        doc = snap.to_dict()
        return None if self._expired(doc) else doc["v"]

    async def take(self, key):
        from google.cloud import firestore
        ref = self._col.document(self._doc_id(key))
        transaction = self._db.transaction()

        @firestore.async_transactional
        async def _take(tx):
            snap = await ref.get(transaction=tx)
            if not snap.exists:
                return None
            tx.delete(ref)
            doc = snap.to_dict()
            return None if self._expired(doc) else doc["v"]

        return await _take(transaction)

    async def swap(self, key, value, ttl):
        from datetime import datetime, timezone
        from google.cloud import firestore
        ref = self._col.document(self._doc_id(key))
        doc = {"v": value}
        if ttl is not None:
            doc["expires_at"] = datetime.fromtimestamp(time.time() + ttl, tz=timezone.utc)

        @firestore.async_transactional
        async def _swap(tx):
            snap = await ref.get(transaction=tx)
            if not snap.exists:
                return None
            old = snap.to_dict()
            if self._expired(old):
                return None
            tx.set(ref, doc)
            return old["v"]

        return await _swap(self._db.transaction())

    async def delete(self, key):
        await self._col.document(self._doc_id(key)).delete()


def make_store(kind: str, collection: str = "oauth") -> Store:
    if kind == "memory":
        return MemoryStore()
    if kind == "firestore":
        return FirestoreStore(collection)
    raise ValueError(f"unknown SHERLOCK_AUTH_STORE {kind!r} (use 'firestore' or 'memory')")
