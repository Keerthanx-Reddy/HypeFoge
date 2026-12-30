"""Database access layer.

Historically this module had two failure modes behind most of the
"server error on login / upload" reports:

1. If MongoDB was not (yet) reachable — e.g. `python server.py` without a
   local Mongo, or the backend starting before Mongo in docker-compose —
   `init_db()` swallowed the error, stored a lazy client anyway, and then
   EVERY request hung for the server-selection timeout before dying with
   an unhandled 500 (ServerSelectionTimeoutError).
2. `get_db()` created a brand-new client when `db` was None but never
   stored it on the module-level `client`, leaking clients.

Now `init_db()` retries with a short per-attempt timeout for a bounded
window (covers Mongo warm-up in Docker), and if Mongo is still
unreachable it falls back to an in-memory store that implements the
small subset of the Motor API this app uses. The app keeps working
(login, projects, uploads); data simply won't survive a restart, and
the health endpoint reports the fallback mode. The `.env` file is
loaded here (and in server.py) because python-dotenv was in
requirements but never actually called — MONGO_URL / DB_NAME from
backend/.env were silently ignored in manual (non-Docker) runs.
"""

import os
import copy
import re
import uuid
import asyncio

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover - dotenv is a hard requirement
    pass

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError

MONGO_URL = os.getenv("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.getenv("DB_NAME", "hyperforge")
# Total budget (seconds) spent retrying Mongo at startup before falling
# back to memory. docker-compose waits for Mongo's healthcheck, so this
# is just a safety net for manual runs — keep it short.
MONGO_STARTUP_TIMEOUT = float(os.getenv("MONGO_STARTUP_TIMEOUT", "10"))
MONGO_SELECTION_TIMEOUT_MS = int(os.getenv("MONGO_SELECTION_TIMEOUT_MS", "2000"))

client = None
db = None
_using_fallback = False
_mongo_connected = False


def is_fallback_mode() -> bool:
    return _using_fallback


def mongo_connected() -> bool:
    return _mongo_connected


def _new_client() -> AsyncIOMotorClient:
    return AsyncIOMotorClient(
        MONGO_URL,
        serverSelectionTimeoutMS=MONGO_SELECTION_TIMEOUT_MS,
        connectTimeoutMS=MONGO_SELECTION_TIMEOUT_MS,
    )


# ---------------------------------------------------------------------------
# Minimal in-memory Motor-compatible store (fallback only)
# ---------------------------------------------------------------------------

def _matches(doc: dict, filt: dict) -> bool:
    """Equality matching for the filter shapes this app uses, plus a
    simple case-insensitive $regex for legacy mixed-case emails."""
    for key, expected in (filt or {}).items():
        if isinstance(expected, dict) and "$regex" in expected:
            value = doc.get(key)
            if not isinstance(value, str):
                return False
            flags = re.IGNORECASE if "i" in expected.get("$options", "") else 0
            if not re.search(expected["$regex"], value, flags):
                return False
        elif doc.get(key) != expected:
            return False
    return True


class _MemCursor:
    def __init__(self, docs):
        self._docs = docs
        self._sort_key = None
        self._sort_dir = 1

    def sort(self, key, direction=1):
        self._sort_key = key
        self._sort_dir = direction
        return self

    def _materialize(self):
        docs = list(self._docs)
        if self._sort_key:
            docs.sort(
                key=lambda d: (d.get(self._sort_key) is None, d.get(self._sort_key)),
                reverse=self._sort_dir == -1,
            )
        return docs

    async def to_list(self, length=None):
        docs = self._materialize()
        return copy.deepcopy(docs if length is None else docs[:length])

    def __aiter__(self):
        self._iter = iter(self._materialize())
        return self

    async def __anext__(self):
        try:
            return copy.deepcopy(next(self._iter))
        except StopIteration:
            raise StopAsyncIteration


class _MemResult:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _MemCollection:
    def __init__(self, name):
        self._name = name
        self._docs = []
        self._unique_fields = set()

    async def create_index(self, field, unique=False, **_kwargs):
        if unique:
            self._unique_fields.add(field)
        return field

    def _check_unique(self, candidate, exclude_id=None):
        for field in self._unique_fields:
            value = candidate.get(field)
            if value is None:
                continue
            for existing in self._docs:
                if exclude_id is not None and existing.get("_id") == exclude_id:
                    continue
                if existing.get(field) == value:
                    raise DuplicateKeyError(
                        f"E11000 duplicate key error collection: {self._name}.{field}"
                    )

    async def insert_one(self, doc):
        stored = copy.deepcopy(doc)
        stored.setdefault("_id", uuid.uuid4().hex)
        self._check_unique(stored)
        self._docs.append(stored)
        if "_id" not in doc:
            doc["_id"] = stored["_id"]
        return _MemResult(inserted_id=stored["_id"])

    async def find_one(self, filt=None):
        for doc in self._docs:
            if _matches(doc, filt or {}):
                return copy.deepcopy(doc)
        return None

    def find(self, filt=None):
        matched = [d for d in self._docs if _matches(d, filt or {})]
        return _MemCursor([copy.deepcopy(d) for d in matched])

    async def update_one(self, filt, update, upsert=False):
        changes = (update or {}).get("$set", {})
        for doc in self._docs:
            if _matches(doc, filt or {}):
                candidate = {**doc, **copy.deepcopy(changes)}
                self._check_unique(candidate, exclude_id=doc.get("_id"))
                doc.update(copy.deepcopy(changes))
                return _MemResult(matched_count=1, modified_count=1, upserted_id=None)
        if upsert:
            new_doc = {**(filt or {}), **copy.deepcopy(changes)}
            # Only equality-style filter entries can seed a new document.
            new_doc = {k: v for k, v in new_doc.items() if not isinstance(v, dict)}
            await self.insert_one(new_doc)
            return _MemResult(matched_count=0, modified_count=0, upserted_id=new_doc.get("_id"))
        return _MemResult(matched_count=0, modified_count=0, upserted_id=None)

    async def delete_one(self, filt):
        for idx, doc in enumerate(self._docs):
            if _matches(doc, filt or {}):
                del self._docs[idx]
                return _MemResult(deleted_count=1)
        return _MemResult(deleted_count=0)

    async def delete_many(self, filt):
        before = len(self._docs)
        self._docs = [d for d in self._docs if not _matches(d, filt or {})]
        return _MemResult(deleted_count=before - len(self._docs))

    async def count_documents(self, filt):
        return sum(1 for d in self._docs if _matches(d, filt or {}))


class _MemDB:
    def __init__(self):
        self._collections = {}

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self._collection(name)

    def _collection(self, name):
        if name not in self._collections:
            self._collections[name] = _MemCollection(name)
        return self._collections[name]

    def __getitem__(self, name):
        return self._collection(name)

    async def command(self, *args, **_kwargs):
        return {"ok": 1}


# ---------------------------------------------------------------------------
# Connection management
# ---------------------------------------------------------------------------

async def _ensure_indexes(database) -> None:
    try:
        await database.users.create_index("email", unique=True)
    except Exception as e:  # existing duplicates etc. — never block startup
        print(f"Warning: could not create users.email index: {e}")


async def init_db():
    global client, db, _using_fallback, _mongo_connected

    client = _new_client()
    candidate = client[DB_NAME]

    deadline = asyncio.get_event_loop().time() + MONGO_STARTUP_TIMEOUT
    attempt = 0
    while True:
        attempt += 1
        try:
            await client.server_info()
            db = candidate
            _using_fallback = False
            _mongo_connected = True
            await _ensure_indexes(db)
            print("Connected to MongoDB successfully.")
            return
        except Exception as e:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                print(
                    f"MongoDB unreachable at {MONGO_URL} after {attempt} attempt(s) "
                    f"({e}). Falling back to the in-memory store — data will NOT "
                    "survive a restart. Start MongoDB (see docker-compose.yml) "
                    "for persistence."
                )
                db = _MemDB()
                _using_fallback = True
                _mongo_connected = False
                await _ensure_indexes(db)
                return
            await asyncio.sleep(min(1.0, remaining))


def get_db():
    global client, db
    if db is None:
        # init_db() normally runs at app startup; this lazy path keeps
        # imports/scripts that skip lifespan from crashing outright.
        if client is None:
            client = _new_client()
        db = client[DB_NAME]
    return db
