"""
The document collections every service reads and writes, and the Firestore backend.

The module keeps its name from the Google era. What it holds now:

* **The collection registry.** Every `firestore_*` variable below is one collection, served by
  whichever backend DATABASE_BACKEND names - Azure SQL (`app.core.sqldb`) in every real
  deployment. The names stayed so the fifty files that import them did not have to change.
* **The Firestore backend** (`FirestoreService`, `initialize_firebase`). No longer the live
  store: it is kept to read the frozen pre-migration backup, and runs only when
  DATABASE_BACKEND=firestore.
* **Shared plumbing** both backends use: the reference-document cache, id generation,
  hydration of references and the delete-with-dependents guard.

Sign-in does not live here; see `app.core.identity`.
"""

import os
import copy
import logging
import threading
import time
import types
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any, Type, TypeVar, get_args, get_origin

try:
    from google.api_core.exceptions import GoogleAPICallError, ResourceExhausted
except ModuleNotFoundError:
    # The Google libraries are only needed by the retired Firestore backend (kept to read the
    # frozen backup), and are no longer installed on the Azure deployment.
    class GoogleAPICallError(Exception):
        pass

    class ResourceExhausted(GoogleAPICallError):
        pass

from app.core.config import settings
from app.core.enums import UserRole
from app.core.sqldb import DatabaseUnavailable

logger = logging.getLogger("firebase_db")

db_firestore = None
firebase_initialized = False

# Initialization is reached from request threads, the reminder scheduler, and import time
# alike. Without this, two threads can both decide the SDK is uninitialized and both call
# initialize_app(), and the loser poisons the state for everyone.
_init_lock = threading.RLock()

T = TypeVar("T")

# Sentinel distinguishing "not cached" from "cached as None" (a known-missing document).
_MISS = object()


class _DocumentCache:
    """
    Process-wide TTL cache for documents.

    Every database round trip costs hundreds of milliseconds from outside the database's
    region, so the dominant cost of a request is the number of calls it makes, not the
    volume of data. Reference collections (users, classes, subjects) are small, change
    rarely, and are read repeatedly while hydrating list responses - caching them removes
    the majority of those calls.

    Writes invalidate the affected key immediately, so a caller never reads back its own
    stale write.
    """

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], tuple[float, dict | None]] = {}
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, collection: str, doc_id: str, ttl: float) -> Any:
        key = (collection, str(doc_id))
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self.misses += 1
                return _MISS

            cached_at, value = entry
            if time.monotonic() - cached_at > ttl:
                del self._store[key]
                self.misses += 1
                return _MISS

            self.hits += 1
            return value

    def put(self, collection: str, doc_id: str, value: dict | None) -> None:
        with self._lock:
            self._store[(collection, str(doc_id))] = (time.monotonic(), value)

    def invalidate(self, collection: str, doc_id: str | None = None) -> None:
        with self._lock:
            if doc_id is not None:
                self._store.pop((collection, str(doc_id)), None)
            else:
                for key in [k for k in self._store if k[0] == collection]:
                    del self._store[key]

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self.hits = 0
            self.misses = 0

    def stats(self) -> dict:
        with self._lock:
            total = self.hits + self.misses
            return {
                "entries": len(self._store),
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate": round(self.hits / total, 3) if total else 0.0,
            }


document_cache = _DocumentCache()


# ---------------------------------------------------------------------------------------
# The quota circuit breaker
#
# When Firestore says the daily quota is gone, every further call for the rest of the day
# says the same - after a network round trip and the client library's own retries. Four
# background sweeps and every request were each finding that out separately, at a traceback
# apiece. So the first refusal is remembered, and for the next few minutes every read fails
# at once, from here, with the same exception the caller already handles. The block lapses
# on its own so a lifted quota is noticed without a restart.
# ---------------------------------------------------------------------------------------

QUOTA_BACKOFF_SECONDS = 300.0
_quota_blocked_until = 0.0
_quota_lock = threading.Lock()


def quota_blocked_for() -> float:
    """Seconds until Firestore is tried again, or 0 when it is not being backed off."""
    with _quota_lock:
        return max(0.0, _quota_blocked_until - time.monotonic())


def _note_quota_exhausted() -> None:
    global _quota_blocked_until
    with _quota_lock:
        _quota_blocked_until = time.monotonic() + QUOTA_BACKOFF_SECONDS
    logger.error(
        "Firestore quota exhausted; failing reads fast for the next %.0f seconds.",
        QUOTA_BACKOFF_SECONDS,
    )


def _assert_quota() -> None:
    remaining = quota_blocked_for()
    if remaining > 0:
        raise ResourceExhausted(
            f"Quota exceeded (not retrying for another {remaining:.0f}s)."
        )


class _quota_guard:
    """`with _quota_guard():` around a Firestore call - fails fast while backed off,
    and starts the back-off when the call itself is refused for quota."""

    def __enter__(self):
        _assert_quota()
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is not None and isinstance(exc, ResourceExhausted):
            _note_quota_exhausted()
        return False


def log_backend_failure(log: logging.Logger, label: str, exc: BaseException) -> None:
    """
    How a background sweep reports a failure.

    A database refusal - over quota, unreachable - is one line, because the traceback says
    nothing the message does not and four sweeps print it every cycle. Anything else keeps
    the traceback: that is a bug, and the stack is how it gets found.
    """
    if isinstance(exc, (GoogleAPICallError, DatabaseUnavailable)):
        log.warning("%s: database unavailable - %s", label, getattr(exc, "message", exc))
    else:
        log.exception("%s", label)


def serialize_model(instance: Any) -> dict[str, Any]:
    if is_dataclass(instance):
        raw = asdict(instance)
    else:
        raw = dict(instance)

    payload: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            payload[key] = None
        elif isinstance(value, datetime):
            payload[key] = value.isoformat()
        elif isinstance(value, date):
            payload[key] = value.isoformat()
        elif isinstance(value, Enum):
            payload[key] = value.value
        else:
            payload[key] = value
    return payload


def hydrate_model(model_cls: Type[T], data: dict[str, Any] | None) -> T | None:
    if not data:
        return None

    kwargs: dict[str, Any] = {}
    for field_name, field in model_cls.__dataclass_fields__.items():
        if field_name not in data:
            continue
        kwargs[field_name] = _coerce_value(data[field_name], field.type)

    return model_cls(**kwargs)


def _coerce_value(value: Any, annotation: Any) -> Any:
    if value is None:
        return None

    origin = get_origin(annotation)
    if origin is not None:
        if origin in (types.UnionType, getattr(types, "UnionType", None)):
            args = [arg for arg in get_args(annotation) if arg is not type(None)]
            if args:
                return _coerce_value(value, args[0])
        if origin in (list, tuple, set):
            return value

    if isinstance(value, Enum):
        return value

    if annotation is datetime:
        if isinstance(value, datetime):
            return value
        return datetime.fromisoformat(str(value))

    if annotation is date:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value))

    if isinstance(annotation, type) and issubclass(annotation, Enum):
        if isinstance(value, annotation):
            return value
        return annotation(value)

    if annotation is bool:
        return bool(value)

    if annotation is int:
        return int(value)

    if annotation is float:
        return float(value)

    return value


def _create_default_app(firebase_admin, credentials):
    """
    Creates the default Firebase app from whichever credentials this deployment provides.

    Callers must have established that no default app exists yet; creating a second one
    raises.
    """
    cred_path = settings.FIREBASE_CREDENTIALS_PATH
    gcp_cred_path = settings.GOOGLE_APPLICATION_CREDENTIALS

    if os.path.exists(cred_path):
        firebase_admin.initialize_app(credentials.Certificate(cred_path))
        logger.info(f"Firebase Admin SDK initialized using certificate: {cred_path}")
    elif os.path.exists(gcp_cred_path):
        firebase_admin.initialize_app(credentials.Certificate(gcp_cred_path))
        logger.info(f"Firebase Admin SDK initialized using GCP credentials: {gcp_cred_path}")
    else:
        firebase_admin.initialize_app(options={"projectId": settings.GCP_PROJECT_ID})
        logger.info(f"Firebase Admin SDK initialized using Default Credentials for project: {settings.GCP_PROJECT_ID}")


def initialize_firebase():
    """
    Initializes Firebase Admin SDK using service account JSON credentials certificate or Application Default Credentials.
    Provides Cloud Firestore DB client (`db_firestore`). Only reached when DATABASE_BACKEND is
    `firestore`, i.e. when reading the frozen pre-Azure backup.

    Safe to call repeatedly and from several threads. That matters because the default app
    outlives a failure anywhere later in this function: if `firestore.client()` raised after
    initialize_app() had already succeeded, every later attempt used to call initialize_app()
    a second time, get "The default Firebase app already exists", and swallow it as a generic
    failure. Firestore then stayed unavailable for the life of the process - every read
    short-circuiting to an empty list and every token verification failing with 401 - long
    after the original transient fault had passed. An existing default app is now adopted
    instead of re-created.
    """
    global db_firestore, firebase_initialized

    if firebase_initialized:
        return db_firestore

    try:
        import firebase_admin
        from firebase_admin import credentials, firestore

        with _init_lock:
            # Another thread may have finished while this one waited for the lock.
            if firebase_initialized:
                return db_firestore

            try:
                firebase_admin.get_app()
            except ValueError:
                # No default app yet - the only state in which creating one is legal.
                _create_default_app(firebase_admin, credentials)

            db_firestore = firestore.client()
            firebase_initialized = True
            return db_firestore

    except ModuleNotFoundError as e:
        logger.warning(
            "Firebase Admin SDK cannot be imported: %s. Install the 'firebase-admin' package and ensure the application is running in the correct Python environment.",
            e,
        )
        firebase_initialized = False
        return None
    except Exception as e:
        logger.warning(f"Could not initialize Firebase Admin SDK: {e}. Ensure credentials are available and configured correctly.")
        firebase_initialized = False
        return None


class FirestoreService:
    """
    Firestore repository helper for CRUD operations on a specific Firestore collection.

    The retired backend, kept for reading the frozen backup. `app.core.sqldb.SqlDocumentService`
    implements the same interface on Azure SQL and is what DATABASE_BACKEND=azuresql serves.
    """

    def __init__(self, collection_name: str, cacheable: bool = False):
        self.collection_name = collection_name
        # Only reference collections are cached. Transactional records (attendance, grades)
        # must always read through so a client never sees its own write go missing.
        self.cacheable = cacheable

    @property
    def _db(self):
        """
        Resolved per access rather than captured in __init__.

        Every service below is a module-level singleton built while this module is being
        imported, which is the least reliable moment in the process to reach a network
        service. Binding the result then meant one unlucky import left all twelve of them
        holding None for the life of the worker, and each endpoint answering `200 []`
        forever - the failure that looks exactly like an empty database. initialize_firebase()
        memoizes success, so on the normal path this is a global lookup and nothing more.
        """
        return initialize_firebase()

    @property
    def is_available(self) -> bool:
        return self._db is not None

    @property
    def _ttl(self) -> float:
        return settings.REFERENCE_CACHE_TTL_SECONDS

    def add_document(self, doc_id: str, data: dict) -> dict:
        """
        Creates or updates a Firestore document using merge semantics.
        """
        if self.cacheable:
            # The whole collection, not just the document: a cached list or query
            # result for this collection is now wrong too.
            document_cache.invalidate(self.collection_name)

        if not self.is_available:
            logger.warning(f"Firestore unavailable. Mocking add to collection '{self.collection_name}'.")
            normalized = self._normalize_document(dict(data))
            normalized["id"] = doc_id
            return normalized

        doc_ref = self._db.collection(self.collection_name).document(str(doc_id))
        with _quota_guard():
            doc_ref.set(data, merge=True)
        normalized = self._normalize_document(dict(data))
        normalized["id"] = doc_id
        return normalized

    def create_document(self, doc_id: str, data: dict) -> bool:
        """
        Creates a document only if that ID is free. Returns False when it already exists.

        Unlike `add_document`, which merges, this maps onto Firestore's `create` and is
        therefore atomic. That is what makes it usable as a claim: two server workers racing
        to send the same class reminder both attempt the create, exactly one wins, and the
        loser skips instead of sending a duplicate email.
        """
        if self.cacheable:
            document_cache.invalidate(self.collection_name, doc_id)

        if not self.is_available:
            logger.warning(
                "Firestore unavailable. Cannot claim '%s/%s'.", self.collection_name, doc_id
            )
            return False

        try:
            self._db.collection(self.collection_name).document(str(doc_id)).create(data)
            return True
        except Exception as exc:
            # AlreadyExists is the expected, uninteresting case; anything else is worth a log.
            if type(exc).__name__ == "AlreadyExists":
                return False
            logger.warning(
                "Could not create '%s/%s': %s", self.collection_name, doc_id, exc
            )
            return False

    def get_document(self, doc_id: str) -> dict | None:
        """Fetches a single document by ID, served from cache for reference collections."""
        if not self.is_available:
            return None

        if self.cacheable:
            cached = document_cache.get(self.collection_name, doc_id, self._ttl)
            if cached is not _MISS:
                return cached

        doc_ref = self._db.collection(self.collection_name).document(str(doc_id))
        with _quota_guard():
            doc = doc_ref.get()

        result = None
        if doc.exists:
            data = doc.to_dict()
            data["id"] = doc.id
            result = self._normalize_document(data)

        if self.cacheable:
            document_cache.put(self.collection_name, doc_id, result)
        return result

    def get_documents(self, doc_ids: list[str | int]) -> dict[str, dict]:
        """
        Fetches many documents in a single round trip via Firestore's batched get.

        This is the core performance primitive: resolving 8 documents one at a time costs
        roughly 850 ms each, while one batched call resolves all 8 in about 50 ms each.
        Cached entries are served locally and only the remainder is requested.

        Returns a mapping of string document ID to document.
        """
        resolved: dict[str, dict] = {}
        wanted = {str(d) for d in doc_ids if d is not None}
        if not wanted or not self.is_available:
            return resolved

        outstanding = set(wanted)

        if self.cacheable:
            for doc_id in list(outstanding):
                cached = document_cache.get(self.collection_name, doc_id, self._ttl)
                if cached is not _MISS:
                    outstanding.discard(doc_id)
                    if cached is not None:
                        resolved[doc_id] = cached

        if not outstanding:
            return resolved

        collection = self._db.collection(self.collection_name)
        refs = [collection.document(doc_id) for doc_id in outstanding]

        try:
            snapshots = list(self._db.get_all(refs))
        except Exception as exc:
            # Fall back to individual reads so a batch failure degrades speed, not behaviour.
            logger.warning("Batched read failed for '%s' (%s); falling back to single reads.",
                           self.collection_name, exc)
            for doc_id in outstanding:
                found = self.get_document(doc_id)
                if found:
                    resolved[doc_id] = found
            return resolved

        returned: set[str] = set()
        for snapshot in snapshots:
            returned.add(snapshot.id)
            if snapshot.exists:
                data = snapshot.to_dict()
                data["id"] = snapshot.id
                document = self._normalize_document(data)
                resolved[snapshot.id] = document
                if self.cacheable:
                    document_cache.put(self.collection_name, snapshot.id, document)
            elif self.cacheable:
                document_cache.put(self.collection_name, snapshot.id, None)

        # Cache negatives for ids Firestore did not return at all, so repeated hydration of
        # a dangling reference does not re-query every time.
        if self.cacheable:
            for missing in outstanding - returned:
                document_cache.put(self.collection_name, missing, None)

        return resolved

    def get_document_by_field(self, field: str, value: Any) -> dict | None:
        """Fetches the first matching document for a field equality query."""
        matches = self.query_documents(field, "==", value)
        return matches[0] if matches else None

    def get_next_numeric_id(self) -> int:
        """
        Returns a new numeric document ID.

        This previously streamed the entire collection on every create to find the maximum
        ID, costing a full round trip (~880 ms) and growing linearly with collection size.
        IDs are now generated from a monotonic clock with a per-process counter, which
        needs no Firestore access at all and stays consistent with the millisecond-timestamp
        IDs already in the database.
        """
        return generate_id()

    # Cached list and query results live in the same store as documents, under ids no
    # document can have. Every write to a cacheable collection drops the whole collection,
    # so a caller never reads back a list that predates its own write.
    _LIST_KEY = "__list__"

    def _cached_rows(self, key: str) -> list[dict] | None:
        if not self.cacheable:
            return None
        cached = document_cache.get(self.collection_name, key, self._ttl)
        if cached is _MISS or cached is None:
            return None
        # A copy, because callers mutate what they are handed - a planner appending to a
        # group's member list must not append to the cache.
        return copy.deepcopy(cached)

    def _store_rows(self, key: str, rows: list[dict]) -> None:
        if self.cacheable:
            document_cache.put(self.collection_name, key, copy.deepcopy(rows))

    def query_documents(self, field: str, op: str, value: Any) -> list[dict]:
        """
        Queries Firestore collection matching field conditions.

        Served from the cache for reference collections, like `get_document`. Firestore
        bills every document a query returns as a read, and the same "students in this
        class" or "packages on offer" query runs on every screen that lists them - which is
        what burnt through the free tier's daily read quota before this was cached.
        """
        if not self.is_available:
            return []

        key = f"__query__:{field}:{op}:{value!r}"
        cached = self._cached_rows(key)
        if cached is not None:
            return cached

        collection = self._db.collection(self.collection_name)
        try:
            from google.cloud.firestore_v1.base_query import FieldFilter
            query = collection.where(filter=FieldFilter(field, op, value))
        except ImportError:
            # Older client libraries only support the positional form.
            query = collection.where(field, op, value)

        results = []
        with _quota_guard():
            for doc in query.stream():
                d = doc.to_dict()
                d["id"] = doc.id
                results.append(self._normalize_document(d))

        self._store_rows(key, results)
        return results

    def list_all(self) -> list[dict]:
        """Lists all documents in a Firestore collection. Cached for reference collections."""
        if not self.is_available:
            return []

        cached = self._cached_rows(self._LIST_KEY)
        if cached is not None:
            return cached

        results = []
        with _quota_guard():
            for doc in self._db.collection(self.collection_name).stream():
                d = doc.to_dict()
                d["id"] = doc.id
                results.append(self._normalize_document(d))

        self._store_rows(self._LIST_KEY, results)
        return results

    def delete_document(self, doc_id: str) -> bool:
        """Deletes a document from Firestore."""
        if self.cacheable:
            document_cache.invalidate(self.collection_name)

        if not self.is_available:
            return False

        with _quota_guard():
            self._db.collection(self.collection_name).document(str(doc_id)).delete()
        return True

    def _normalize_document(self, data: dict) -> dict:
        if data is None:
            return data

        normalized = dict(data)
        if "id" in normalized and isinstance(normalized["id"], str) and normalized["id"].isdigit():
            normalized["id"] = int(normalized["id"])
        return normalized


_id_lock = threading.Lock()
_last_issued_id = 0


def generate_id() -> int:
    """
    Generates a millisecond-timestamp ID without touching Firestore.

    Two creates inside the same millisecond would otherwise collide, so the counter never
    returns a value it has already issued in this process: it advances by one instead.
    IDs stay sortable by creation time and match the format already stored.
    """
    global _last_issued_id

    with _id_lock:
        candidate = int(datetime.utcnow().timestamp() * 1000)
        if candidate <= _last_issued_id:
            candidate = _last_issued_id + 1
        _last_issued_id = candidate
        return candidate


def prefetch_references(records: list[dict], *specs: tuple[str, "FirestoreService"]) -> None:
    """
    Warms the cache for every document a set of records is about to hydrate.

    Hydration resolves references one at a time, so rendering N records costs N x (number
    of reference fields) round trips - the classic N+1 problem, and the reason a four-row
    enrollment list took over seven seconds. Calling this first collapses all of those
    lookups into one batched read per collection; the subsequent per-record hydration then
    hits the cache and performs no I/O.

    Each spec is a (field_name, service) pair, e.g. ("teacher_id", firestore_users).
    """
    if not records:
        return

    by_service: dict[int, tuple[FirestoreService, set]] = {}
    for field_name, service in specs:
        _, ids = by_service.setdefault(id(service), (service, set()))
        for record in records:
            value = record.get(field_name)
            if value is not None:
                ids.add(value)

    # One batched read per collection, and the collections are independent of each other,
    # so issue them concurrently: three sequential batches cost three network waits, in
    # parallel they cost one.
    pending = {
        service.collection_name: (service, list(ids))
        for service, ids in by_service.values()
        if ids
    }
    if not pending:
        return

    if len(pending) == 1:
        service, ids = next(iter(pending.values()))
        service.get_documents(ids)
        return

    from app.core.concurrency import run_parallel

    run_parallel({
        name: (lambda s=service, i=ids: s.get_documents(i))
        for name, (service, ids) in pending.items()
    })


def prefetch_academic(records: list[dict]) -> None:
    """
    Warms the cache for the reference fields every academic record shares.

    Attendance, topics, meetings, materials, and grades all hydrate the same trio of
    student/teacher, class, and subject, so one helper covers every list endpoint.
    """
    prefetch_references(
        records,
        ("student_id", firestore_users),
        ("teacher_id", firestore_users),
        ("class_id", firestore_classes),
        ("subject_id", firestore_subjects),
    )


def _resolve_document(collection_service: FirestoreService, key: str | int) -> dict | None:
    return collection_service.get_document(str(key)) if key is not None else None


def require_document(collection_service: FirestoreService, doc_id: str | int, label: str) -> dict:
    """
    Fetches a document or raises a 404 naming the resource.
    Replaces the repeated get-then-check-then-raise blocks across the routers.
    """
    from fastapi import HTTPException

    document = collection_service.get_document(str(doc_id))
    if not document:
        raise HTTPException(status_code=404, detail=f"{label} not found")
    return document


def assert_owner(record: dict, current_user: Any, label: str = "record") -> None:
    """
    Ensures the acting user may modify the record.

    Admins bypass the check. So does the class teacher of the class the record belongs to:
    being answerable for a class means being able to correct what the subject teachers filed
    against it, which is the whole reason the role exists. Everyone else may only touch their
    own records, and gets a 403 naming what they tried to reach.
    """
    from fastapi import HTTPException

    if getattr(current_user, "role", None) == UserRole.ADMIN:
        return

    if record.get("teacher_id") == getattr(current_user, "id", None):
        return

    # Imported here rather than at module scope: app.services.permissions reads the collections
    # defined at the bottom of this module, so a top-level import would be circular.
    from app.services.permissions import is_class_teacher_of

    if is_class_teacher_of(current_user, record.get("class_id")):
        return

    raise HTTPException(
        status_code=403,
        detail=f"You can only modify your own {label}, or those of a class you are class teacher of",
    )


def delete_with_dependencies(
    collection_service: FirestoreService,
    doc_id: str | int,
    label: str,
    dependencies: list[tuple[str, FirestoreService, str]],
    force: bool = False,
) -> None:
    """
    Deletes a document after checking that nothing still references it.

    `dependencies` is a list of (human_label, referencing_service, field_name) tuples.
    Without `force`, a blocking reference raises 409 naming the resource and count.
    With `force`, the referencing documents are deleted first (cascade).
    """
    from fastapi import HTTPException

    from app.core.concurrency import run_parallel

    require_document(collection_service, doc_id, label)

    key = _as_key(doc_id)

    # The dependency checks are independent of one another, so run them concurrently.
    # Sequentially, seven checks meant seven network waits and a delete that took ~6s.
    found = run_parallel({
        dep_label: (lambda s=dep_service, f=dep_field: s.query_documents(f, "==", key))
        for dep_label, dep_service, dep_field in dependencies
    })

    services_by_label = {dep_label: dep_service for dep_label, dep_service, _ in dependencies}

    blocking: list[str] = []
    cascade: list[tuple[FirestoreService, dict]] = []

    for dep_label, _, _ in dependencies:
        referencing = found.get(dep_label) or []
        if not referencing:
            continue
        if force:
            cascade.extend((services_by_label[dep_label], doc) for doc in referencing)
        else:
            blocking.append(f"{len(referencing)} {dep_label}")

    if blocking:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot delete {label} because it is still referenced by: {', '.join(blocking)}. "
                "Remove them first, or retry with ?force=true to cascade."
            ),
        )

    if cascade:
        run_parallel({
            f"{dep_service.collection_name}:{doc['id']}":
                (lambda s=dep_service, d=doc: s.delete_document(str(d["id"])))
            for dep_service, doc in cascade
        })

    collection_service.delete_document(str(doc_id))


def _as_key(doc_id: str | int) -> Any:
    """
    Firestore equality queries are type-sensitive. Reference fields are stored as integers,
    so a string path parameter must be coerced before querying.
    """
    if isinstance(doc_id, str) and doc_id.isdigit():
        return int(doc_id)
    return doc_id


def hydrate_teacher_mapping(mapping: dict) -> dict:
    return {
        "id": mapping["id"],
        "teacher": _resolve_document(firestore_users, mapping.get("teacher_id")),
        "subject": _resolve_document(firestore_subjects, mapping.get("subject_id")),
        "class_room": _resolve_document(firestore_classes, mapping.get("class_id")),
    }


def hydrate_class_teacher_mapping(mapping: dict) -> dict:
    return {
        "id": mapping["id"],
        "teacher": _resolve_document(firestore_users, mapping.get("teacher_id")),
        "class_room": _resolve_document(firestore_classes, mapping.get("class_id")),
        "assigned_at": mapping.get("assigned_at"),
    }


def hydrate_student_enrollment(enrollment: dict) -> dict:
    return {
        "id": enrollment["id"],
        "student": _resolve_document(firestore_users, enrollment.get("student_id")),
        "class_room": _resolve_document(firestore_classes, enrollment.get("class_id")),
    }


def hydrate_attendance(record: dict) -> dict:
    hydrated = {
        "id": record["id"],
        "student_id": record.get("student_id"),
        "student": _resolve_document(firestore_users, record.get("student_id")),
        "class_id": record.get("class_id"),
        "class_room": _resolve_document(firestore_classes, record.get("class_id")),
        "subject_id": record.get("subject_id"),
        "subject": _resolve_document(firestore_subjects, record.get("subject_id")),
        "teacher_id": record.get("teacher_id"),
        "date": record.get("date"),
        "status": record.get("status"),
        "remarks": record.get("remarks"),
        "created_at": record.get("created_at"),
    }
    return hydrated


def hydrate_topic(topic: dict) -> dict:
    return {
        "id": topic["id"],
        "class_id": topic.get("class_id"),
        "class_room": _resolve_document(firestore_classes, topic.get("class_id")),
        "subject_id": topic.get("subject_id"),
        "subject": _resolve_document(firestore_subjects, topic.get("subject_id")),
        "teacher_id": topic.get("teacher_id"),
        "teacher": _resolve_document(firestore_users, topic.get("teacher_id")),
        "topic_title": topic.get("topic_title"),
        "description": topic.get("description"),
        "date_covered": topic.get("date_covered"),
        "completion_percentage": topic.get("completion_percentage"),
        "created_at": topic.get("created_at"),
        # Notes, images and voice clips the teacher attached; see teachers.py attachments.
        "attachments": topic.get("attachments") or [],
    }


def _signed(url):
    """Private files (class recordings) as a signed link; everything else unchanged."""
    if not url:
        return url
    from app.core.azure_blob import sign_private

    return sign_private(url)


def _signed_files(files):
    if not files:
        return files
    return [
        {**f, "file_url": _signed(f.get("file_url")), "web_view_link": _signed(f.get("web_view_link"))}
        for f in files
    ]


def hydrate_live_meeting(meeting: dict) -> dict:
    return {
        "id": meeting["id"],
        "class_id": meeting.get("class_id"),
        "class_room": _resolve_document(firestore_classes, meeting.get("class_id")),
        "subject_id": meeting.get("subject_id"),
        "subject": _resolve_document(firestore_subjects, meeting.get("subject_id")),
        "teacher_id": meeting.get("teacher_id"),
        "teacher": _resolve_document(firestore_users, meeting.get("teacher_id")),
        "title": meeting.get("title"),
        "meeting_link": meeting.get("meeting_link"),
        "recording_url": _signed(meeting.get("recording_url")),
        "recording_published": bool(meeting.get("recording_published")),
        "scheduled_time": meeting.get("scheduled_time"),
        "status": meeting.get("status"),
        "created_at": meeting.get("created_at"),
        "google_event_id": meeting.get("google_event_id"),
        "google_calendar_id": meeting.get("google_calendar_id"),
        "meet_status": meeting.get("meet_status"),
        "meet_error": meeting.get("meet_error"),
        "auto_record": meeting.get("auto_record"),
        "recording_status": meeting.get("recording_status"),
        "recording_error": meeting.get("recording_error"),
        "recording_drive_file_id": meeting.get("recording_drive_file_id"),
        "recording_stored_at": meeting.get("recording_stored_at"),
        "recording_files": _signed_files(meeting.get("recording_files")),
        "duration_minutes": meeting.get("duration_minutes"),
        "uses_class_room": meeting.get("uses_class_room"),
        "meet_access_type": meeting.get("meet_access_type"),
        "meet_access_error": meeting.get("meet_access_error"),
    }


def hydrate_study_material(material: dict) -> dict:
    return {
        "id": material["id"],
        "class_id": material.get("class_id"),
        "class_room": _resolve_document(firestore_classes, material.get("class_id")),
        "subject_id": material.get("subject_id"),
        "subject": _resolve_document(firestore_subjects, material.get("subject_id")),
        "teacher_id": material.get("teacher_id"),
        "teacher": _resolve_document(firestore_users, material.get("teacher_id")),
        "title": material.get("title"),
        "material_type": material.get("material_type"),
        "file_url": _signed(material.get("file_url")),
        "uploaded_at": material.get("uploaded_at"),
        "recording_key": material.get("recording_key"),
        "storage_provider": material.get("storage_provider"),
        "storage_warning": material.get("storage_warning"),
        "external_url": material.get("external_url"),
        "link_kind": material.get("link_kind"),
        "youtube_id": material.get("youtube_id"),
        "description": material.get("description"),
    }


def hydrate_timetable_entry(entry: dict) -> dict:
    return {
        "id": entry["id"],
        "class_id": entry.get("class_id"),
        "class_room": _resolve_document(firestore_classes, entry.get("class_id")),
        "subject_id": entry.get("subject_id"),
        "subject": _resolve_document(firestore_subjects, entry.get("subject_id")),
        "teacher_id": entry.get("teacher_id"),
        "teacher": _resolve_document(firestore_users, entry.get("teacher_id")),
        "day_of_week": entry.get("day_of_week"),
        "start_time": entry.get("start_time"),
        "end_time": entry.get("end_time"),
        "room": entry.get("room"),
        "period_label": entry.get("period_label"),
        "effective_from": entry.get("effective_from"),
        "effective_to": entry.get("effective_to"),
        "is_active": entry.get("is_active", True),
        "created_at": entry.get("created_at"),
        "updated_at": entry.get("updated_at"),
    }


def hydrate_exam_grade(grade: dict) -> dict:
    return {
        "id": grade["id"],
        "student_id": grade.get("student_id"),
        "student": _resolve_document(firestore_users, grade.get("student_id")),
        "class_id": grade.get("class_id"),
        "class_room": _resolve_document(firestore_classes, grade.get("class_id")),
        "subject_id": grade.get("subject_id"),
        "subject": _resolve_document(firestore_subjects, grade.get("subject_id")),
        "teacher_id": grade.get("teacher_id"),
        "teacher": _resolve_document(firestore_users, grade.get("teacher_id")),
        "exam_name": grade.get("exam_name"),
        "marks_obtained": grade.get("marks_obtained"),
        "max_marks": grade.get("max_marks"),
        "grade": grade.get("grade"),
        "remarks": grade.get("remarks"),
        "created_at": grade.get("created_at"),
        "exam_id": grade.get("exam_id"),
    }


# ---------------------------------------------------------------------------------------
# The collections
#
# Declared once, here, on whichever backend `DATABASE_BACKEND` names. The variables keep
# their `firestore_` names whatever is underneath: fifty files import them, and the point
# of the Azure SQL backend (`app.core.sqldb`) is that none of those files can tell the
# difference. Sign-in is the backend's own either way (`app.core.identity`).
# ---------------------------------------------------------------------------------------

def _service(collection_name: str, cacheable: bool = False):
    if settings.DATABASE_BACKEND.strip().lower() == "azuresql":
        from app.core.sqldb import SqlDocumentService

        return SqlDocumentService(
            collection_name, cacheable=cacheable,
            cache=document_cache, miss=_MISS,
            ttl=lambda: settings.REFERENCE_CACHE_TTL_SECONDS,
            id_factory=generate_id,
        )
    return FirestoreService(collection_name, cacheable=cacheable)


# The collections, on whichever backend DATABASE_BACKEND names.
# `cacheable=True` marks small, slow-changing reference data that hydration reads over and
# over; writes invalidate the affected key immediately.
firestore_users = _service("users", cacheable=True)
# Password hashes, one document per user id, kept out of `users` so that no endpoint returning
# a profile can ever return one. Read only at sign-in and password change. See core/identity.py.
firestore_user_credentials = _service("user_credentials")
firestore_classes = _service("class_rooms", cacheable=True)
firestore_subjects = _service("subjects", cacheable=True)
firestore_teacher_mappings = _service("teacher_subject_class_mappings")
# Which teacher is answerable for a class as a whole. Small and slow-changing, but read on
# every authorization check a class teacher makes, so it is queried rather than fetched by id
# and does not benefit from the document cache.
firestore_class_teacher_mappings = _service("class_teacher_mappings")
firestore_student_enrollments = _service("student_enrollments", cacheable=True)
firestore_attendance = _service("attendance_records")
firestore_topics = _service("topics_covered")
firestore_meetings = _service("live_meetings")
firestore_materials = _service("study_materials")
firestore_grades = _service("exam_grades")
# Timetables change rarely and are read on every reminder sweep and every student's
# "today" view, so they earn the reference cache.
firestore_timetable = _service("timetable_entries", cacheable=True)
# One document per reminder actually sent, so a restart or an overlapping sweep cannot
# email the same student about the same period twice.
firestore_reminder_log = _service("reminder_log")
# One document per ACS recording (and per file chunk while it is copied), claimed atomically
# before the video is moved into Blob storage.
# It is what stops two server workers filing the same recording twice, and it doubles as the
# audit trail for where each class recording ended up.
firestore_recording_log = _service("recording_log")

# The exam module. An exam document carries its own question form inline, so a student
# opening a paper and a teacher valuing it both cost one read rather than one per question.
firestore_exams = _service("exams")
# One document per (exam, student), with the id derived from both - see
# `app.services.exams.submission_id`. That makes a double submit an update rather than a
# second script, without a read-then-write race between two tabs.
firestore_exam_submissions = _service("exam_submissions")
# Issued report cards. Snapshots, so they are never cached: a card read back must be the
# version the class teacher last saved, including a remark added seconds ago.
firestore_report_cards = _service("report_cards")

# The exam hydrators live in `app.services.exams` and `app.services.report_cards` rather
# than here beside `hydrate_exam_grade`. They are not plain reference-resolution: an exam's
# window state is computed from the clock, and a student's copy of a paper must have the
# answer key stripped from it. Keeping that logic next to the rules it enforces is what stops
# a second, key-leaking hydrator being written by hand in a router.


# ---------------------------------------------------------------------------------------
# Online tuition collections
#
# A separate set of collections rather than a `program` column on the LMS ones. The two
# products disagree about what the unit of teaching *is*: an LMS record hangs off a class
# that many students share, while a tuition record hangs off one (student, subject, teacher)
# arrangement that by definition nobody else is in. Sharing the collections would mean every
# LMS query grew a filter it does not need, and every tuition query carried a `class_id` that
# means nothing. The infrastructure below - the service, the cache, the batched reads - is
# shared, which is where the actual leverage is.
# ---------------------------------------------------------------------------------------

# The spine of the product: one document per (student, subject) arrangement, naming the one
# teacher who takes it. Read on nearly every tuition request to answer "may this person see
# this?", and changed only when an admin re-maps a subject, so it earns the reference cache.
firestore_tuition_enrollments = _service("tuition_enrollments", cacheable=True)
# Recurring weekly slots, one per enrollment per weekday-and-time. Cached for the same
# reason the LMS timetable is: every conflict check and every "what have I got today" reads
# the whole set for a person.
firestore_tuition_slots = _service("tuition_slots", cacheable=True)
# Concrete classes on concrete dates, materialized from the slots. Never cached: join times,
# attendance and status change during the class itself, and a stale read here would show a
# teacher a class as not started while they are sitting in it.
firestore_tuition_sessions = _service("tuition_sessions")
# Books, notes and recordings shared by admins, teachers and students.
firestore_tuition_library = _service("tuition_library")
# What a student buys - "30 classes for 15,000" - and who is on which package for which
# term. Reference data, cached: both are read on every fee computation.
firestore_tuition_packages = _service("tuition_packages", cacheable=True)
firestore_tuition_package_assignments = _service(
    "tuition_package_assignments", cacheable=True
)
# The per-subject fee plans this collection held were replaced by packages. Nothing reads
# it any more; it stays defined so the reset scripts can clear what an older deployment
# left behind.
firestore_tuition_fee_plans = _service("tuition_fee_plans", cacheable=True)
# Generated bills. Never cached - an issued invoice is read back immediately after a payment
# is recorded against it.
firestore_tuition_invoices = _service("tuition_invoices")
# One document per reminder sent, claimed atomically, exactly as the LMS reminder log works.
firestore_tuition_reminder_log = _service("tuition_reminder_log")
# Runtime configuration an administrator edits without a redeploy: reminder lead times,
# class length, the school timezone. Shared by both products, keyed by program. Small,
# read on every reminder sweep, so it is cached.
firestore_app_settings = _service("app_settings", cacheable=True)


# ---------------------------------------------------------------------------------------
# Shared collections
#
# These belong to neither product. A family, a session year and a notice board are facts
# about the institution, and a school running both products announces one set of term dates
# and bills one household. Where a record needs to know which product it concerns it carries
# a `program` field, which is cheap here precisely because these collections are small - the
# reasoning that kept the teaching collections apart does not apply to them.
# ---------------------------------------------------------------------------------------

# Session years ("2025-26"). A handful of documents, read by nearly every admissions and fee
# query to resolve "the current year", so they earn the reference cache.
firestore_academic_years = _service("academic_years", cacheable=True)
# The basis a student was admitted on, and the concession that comes with it. Same shape and
# same access pattern as the years above.
firestore_admission_categories = _service("admission_categories", cacheable=True)
# What happened in a class's live room: who joined, who started and ended a period, when the
# room was made. Written on every join, so never cached; read by the admin's live board.
firestore_class_room_events = _service("class_room_events")
# How calls went: why each ended and the network or device warnings ACS raised on each
# person's side. Kept apart from the room log so it never crowds a join out of what
# attendance reads. See services/call_quality.py.
firestore_call_quality_events = _service("call_quality_events")
# One row per user: when the LMS last heard from them. See services/presence.py.
firestore_user_presence = _service("user_presence")
# Who was in a class's room each day: one row per participant, with their join and leave
# times. Rebuilt from the room log, which the in-LMS call writes on every connect and hang-up
# (`class_rooms.sync_room_attendance`). Google Meet's own participant records filled it before
# the move to Azure.
firestore_class_room_attendance = _service("class_room_attendance")
# Admission requests posted from the public website form. One document per application,
# carrying the student, parent and address detail the office needs to decide, plus the
# decision itself once made. Never cached: the admin queue must show a request the moment
# it lands, and the status must read back as just written after an admit.
firestore_admission_requests = _service("admission_requests")
# Billing households. Cached: every fee calculation resolves a student's family, and the
# membership changes only when a sibling is admitted or leaves.
firestore_sibling_groups = _service("sibling_groups", cacheable=True)
# Which parent login may see which student. Read on every single request a parent makes, and
# always by query rather than by id, so the document cache cannot help it.
firestore_parent_links = _service("parent_links")
# The notice board, shared by both products and every audience.
firestore_notices = _service("notices")
# Read receipts, keyed `{notice_id}:{user_id}` so a second read overwrites rather than
# duplicating. Never cached: the unread badge must reflect a notice opened a second ago.
firestore_notice_reads = _service("notice_reads")

# ---------------------------------------------------------------------------------------
# School finance
#
# A second billing domain alongside the tuition one, not a widening of it. Tuition bills a
# count of classes that happened; a school bills a structure agreed in advance, in
# instalments, whether or not anybody turned up. See `app.models.finance`.
# ---------------------------------------------------------------------------------------

# The catalogue of what can be charged. Tiny, read on every fee calculation, cached.
firestore_fee_heads = _service("fee_heads", cacheable=True)
# What each cohort is charged. Read whenever a bill is built or previewed; changes only when
# the year's fees are set, so it earns the cache.
firestore_fee_structures = _service("fee_structures", cacheable=True)
# When the money falls due. Same shape and access pattern as the structures.
firestore_instalment_plans = _service("instalment_plans", cacheable=True)
# Sibling, multi-registration and category concessions. Cached for the same reason.
firestore_discount_rules = _service("discount_rules", cacheable=True)
# Issued bills. Never cached - an invoice is read back immediately after a payment lands
# against it, and a stale total here is money.
firestore_fee_invoices = _service("fee_invoices")
# Money received with no invoice on this system - fees paid before it existed, entered as
# opening balances so the collections report can show them. See services/receipts.py.
firestore_fee_receipts = _service("fee_receipts")
# Gateway payment attempts, most of which fail or are abandoned. Never cached, and kept out
# of the invoice's own payments list so a failed attempt never reaches a receipt.
firestore_payment_intents = _service("payment_intents")
# One document per intent credited, created atomically before the money is recorded. The
# payer's page, Razorpay's webhook and the recovery sweep can all report the same payment at
# once; whichever creates this document credits it, and the others stand down.
firestore_payment_claims = _service("payment_claims")

# ---------------------------------------------------------------------------------------
# Approval workflows and coursework
# ---------------------------------------------------------------------------------------

# Requests to teach outside the timetable, awaiting an admin decision. Small, and read by
# the admin queue rather than by id, so the cache would not help.
firestore_extra_classes = _service("extra_class_requests")
# Staff leave applications and their decisions.
firestore_leave_requests = _service("leave_requests")
# A substitute taking one timetable period on one date. Keyed "<entry id>:<date>", so a period
# can have at most one cover on a given day. Reading it here keeps the timetable resolver free
# of any import back into the services that write it.
firestore_period_substitutions = _service("period_substitutions")
# The history of covers: each one set, handed to another teacher, or removed, with who did it
# and when. A removed cover leaves `period_substitutions`, so only this says who took it away.
firestore_cover_changes = _service("cover_changes")
# Support tickets, with their message threads held inline.
firestore_support_tickets = _service("support_tickets")
# Content for the in-app User Guide that admins edit, such as its video links.
firestore_guide_content = _service("guide_content")
# Per-product support contact details, edited by an admin. One document per program, tiny,
# read on every support screen.
firestore_support_contacts = _service("support_contacts", cacheable=True)
# Homework set for classes, and one submission document per (assignment, student) with the
# id derived from both - the same trick exam submissions use to make a double submit an
# update rather than a second script.
firestore_homework = _service("homework_assignments")
firestore_homework_submissions = _service("homework_submissions")

# ---------------------------------------------------------------------------------------
# Arena: quiz battles, rewards and leaderboards. See docs/ARENA.md.
# ---------------------------------------------------------------------------------------

# One ordered list of chapters per class and subject. Read on every arena home and every
# class battle; written by a teacher now and then, so it earns the cache.
firestore_syllabus_chapters = _service("syllabus_chapters", cacheable=True)
# Questions for chapters (scope CLASS) and the school-wide pool (scope GLOBAL).
firestore_question_bank = _service("question_bank")
# Admin-made themed competitions over the global pool.
firestore_arena_challenges = _service("arena_challenges", cacheable=True)
# One document per battle: players, questions (with their keys - never sent as stored),
# bot plan and outcome. The live phase is derived from it and the answers, never stored.
firestore_arena_matches = _service("arena_matches")
# One document per answer, keyed `{match}:{round}:{user}` and created atomically, so a
# player can answer a round once and two players answering together never collide.
firestore_arena_answers = _service("arena_answers")
# One per student: XP, coins, level, stats, items, badges, the battle they are in.
firestore_arena_profiles = _service("arena_profiles")
# Leaderboard rows, keyed `{board}|{period}|{student}`.
firestore_arena_points = _service("arena_points")
# Challenges sent to a classmate.
firestore_arena_invites = _service("arena_invites")
# Quick-match waiting slots, one per pool, claimed with an atomic create.
firestore_arena_queue = _service("arena_queue")
# One-shot claims: finalising a match, starting it, pairing a queue slot.
firestore_arena_claims = _service("arena_claims")
# Virtual lab: experiments set for a class, and students' finished runs (app/services/lab.py).
firestore_lab_assignments = _service("lab_assignments")
firestore_lab_attempts = _service("lab_attempts")


def hydrate_tuition_enrollment(enrollment: dict) -> dict:
    """
    Expands an enrollment's three references.

    Returned in full - student, teacher and subject as whole profiles rather than ids -
    because the brief asks for exactly that: an admin setting up a class wants the student's
    details and the teacher's details in front of them, not two numbers.
    """
    return {
        **enrollment,
        "student": _resolve_document(firestore_users, enrollment.get("student_id")),
        "teacher": _resolve_document(firestore_users, enrollment.get("teacher_id")),
        "subject": _resolve_document(firestore_subjects, enrollment.get("subject_id")),
    }


def hydrate_tuition_slot(slot: dict) -> dict:
    return {
        **slot,
        "student": _resolve_document(firestore_users, slot.get("student_id")),
        "teacher": _resolve_document(firestore_users, slot.get("teacher_id")),
        "subject": _resolve_document(firestore_subjects, slot.get("subject_id")),
    }


def hydrate_tuition_session(session: dict) -> dict:
    return {
        **session,
        "student": _resolve_document(firestore_users, session.get("student_id")),
        "teacher": _resolve_document(firestore_users, session.get("teacher_id")),
        "subject": _resolve_document(firestore_subjects, session.get("subject_id")),
    }


def hydrate_tuition_library_item(item: dict) -> dict:
    return {
        **item,
        "uploader": _resolve_document(firestore_users, item.get("uploaded_by")),
        "subject": _resolve_document(firestore_subjects, item.get("subject_id")),
    }


def prefetch_tuition(records: list[dict]) -> None:
    """
    Warms the cache for a list of tuition records before they are hydrated one by one.

    The same N+1 problem `prefetch_academic` solves for the LMS: a teacher's month of
    sessions resolves the same student and subject sixty times over. One batched read per
    collection replaces sixty individual ones.
    """
    prefetch_references(
        records,
        ("student_id", firestore_users),
        ("teacher_id", firestore_users),
        ("uploaded_by", firestore_users),
        ("subject_id", firestore_subjects),
    )


def all_collections() -> list:
    """Every declared collection service, in declaration order."""
    return [
        value for name, value in globals().items()
        if name.startswith("firestore_") and hasattr(value, "collection_name")
    ]


def database_ready() -> bool:
    """Whether the configured backend can be reached at all - for scripts, before they start."""
    if database_backend() == "azuresql":
        from app.core import sqldb

        return sqldb.is_configured()
    return initialize_firebase() is not None


def database_backend() -> str:
    return "azuresql" if settings.DATABASE_BACKEND.strip().lower() == "azuresql" else "firestore"
