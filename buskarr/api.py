"""A JSON API, for callers that are not a browser.

buskarr's own interface is HTML forms behind a sign-in proxy, which is right
for a person and useless to a companion service asking on someone's behalf.
This module is that second door.

It is **off unless ``BUSKARR_API_KEY`` is set**, and every route requires that
key. An unauthenticated mutation API is not a safe default to ship in a
package other people deploy, and a key that must be chosen deliberately is the
only default that cannot be left switched on by accident.

The API does not fetch or place anything itself. Adds become ``jobs`` rows and
``wants`` rows exactly as the HTML forms' do, and the worker acts on them --
invariant 6, and the reason a discography add returns immediately rather than
holding a request open for the five minutes the walk takes.

Vocabulary stays buskarr's: things are *added* and then *wanted*. A caller
that calls them requests can say so at its own edge.

Each route is a thin wrapper over a plain function of the same name. Calling a
FastAPI route directly leaves its ``Body`` and ``Query`` defaults unresolved --
they arrive as marker objects, not as the values they declare -- so the split
is what makes the logic callable from a test without an HTTP stack. Starlette's
test client needs ``httpx``, which this image does not carry and which would be
a dependency for the whole service bought for a test.
"""
import math
import os
import secrets
import time

from fastapi import APIRouter, Body, Header, HTTPException, Query

from . import bulk, catalog, db

API_VERSION = 1

#: Shared secret. Unset means the API is not mounted at all.
API_KEY = os.environ.get("BUSKARR_API_KEY", "").strip()

#: What can be asked for. An artist is a whole discography, an album a release,
#: a track one song -- buskarr's own three add paths, nothing new.
UNITS = ("artist", "album", "track")

router = APIRouter(prefix="/api/v1")


def _authorise(key: str | None) -> None:
    """Every route's first line. A wrong or missing key is a 401, not a hint."""
    if not API_KEY:
        # Unreachable while the router is only mounted with a key set. Kept so
        # that mounting it another way cannot silently open the door.
        raise HTTPException(status_code=503, detail="API is not enabled.")
    # Constant-time, because this package is public and the comparison is the
    # only thing between a caller and the library.
    if not key or not secrets.compare_digest(key, API_KEY):
        raise HTTPException(status_code=401, detail="Bad or missing API key.")


def _nudge() -> bool:
    """Ask the worker to start now rather than at the end of its sleep."""
    try:
        open(os.environ.get("NUDGE_FILE", "/state/nudge"), "w").close()
        return True
    except OSError:
        return False


@router.get("/capabilities")
def capabilities_route(x_api_key: str | None = Header(default=None)) -> dict:
    return capabilities(x_api_key)


def capabilities(key: str | None) -> dict:
    """What this buskarr can be asked for."""
    _authorise(key)
    return {
        "version": API_VERSION,
        "units": list(UNITS),
        "sources": list(catalog.DEFAULT_ORDER),
        # `add` takes `bulk`, and `states` answers for many references in one call.
        "bulk": True,
        "batchState": True,
    }


@router.get("/search")
def search_route(q: str = Query(""), unit: str = Query("track"),
                 limit: int = Query(20, ge=1, le=50),
                 sources: str = Query(""),
                 x_api_key: str | None = Header(default=None)) -> dict:
    return search(q, unit, limit, x_api_key, sources)


def search(q: str = "", unit: str = "track", limit: int = 20,
           key: str | None = None, sources: str = "") -> dict:
    """Catalogue search for one kind of thing.

    One unit per call rather than all three at once. The HTML page fans out
    because a person typing a name usually has not decided which of the three
    they meant; a caller that asked for albums has decided.

    `sources` narrows it to the named catalogues, comma separated, in their
    usual order. A caller working through a long list asks the quick one first
    and only goes to the rest when it found nothing certain: MusicBrainz is a
    second or more a query and allows one a second.
    """
    _authorise(key)
    if unit not in UNITS:
        raise HTTPException(status_code=400, detail=f"unit must be one of {UNITS}")
    wanted = {name.strip() for name in sources.split(",") if name.strip()}
    unknown = wanted - set(catalog.DEFAULT_ORDER)
    if unknown:
        raise HTTPException(status_code=400,
                            detail=f"unknown source(s): {', '.join(sorted(unknown))}")
    query = q.strip()
    if not query:
        return {"version": API_VERSION, "unit": unit, "query": "", "results": []}
    return {"version": API_VERSION, "unit": unit, "query": query,
            "results": _search(unit, query, limit, wanted)}


def _only(order, sources):
    """The catalogues in `order` that `sources` names, or all of them."""
    return [name for name in order if not sources or name in sources]


def _search(unit: str, query: str, limit: int,
            sources: set[str] | None = None) -> list[dict]:
    """Every source that can answer for this unit, merged.

    A source that raises is skipped rather than failing the search. These are
    three third-party catalogues and any of them can be down or rate-limiting;
    returning the two that answered beats returning nothing.
    """
    if unit == "track":
        per_source = []
        for name in _only(catalog.DEFAULT_ORDER, sources):
            source = catalog.get(name)
            try:
                per_source.append(source.search_tracks(query, limit))
            except Exception:
                continue
        return [_track_row(t) for t in catalog.merge_tracks(per_source)[:limit]]

    out: list[dict] = []
    # Artists lead with MusicBrainz: it is the only source carrying
    # editor-written disambiguation prose, which is the whole difficulty in
    # telling two same-named artists apart.
    order = catalog.ARTIST_ORDER if unit == "artist" else catalog.DEFAULT_ORDER
    for name in _only(order, sources):
        source = catalog.get(name)
        method = getattr(source, f"search_{unit}s", None)
        if method is None:
            continue
        try:
            rows = method(query, limit)
        except Exception:
            continue
        out.extend(_artist_row(r) if unit == "artist" else _album_row(r)
                   for r in rows)
    return out[:limit]


def _image(row: dict) -> str | None:
    """The catalogue's picture of a hit -- a cover, or an artist's photograph.

    https only: whatever this returns is loaded by somebody's phone or browser
    straight from the catalogue. None where the source has no picture, which is
    every MusicBrainz row -- it does not keep any.
    """
    url = row.get("image")
    return url if isinstance(url, str) and url.startswith("https://") else None


def _artist_row(row: dict) -> dict:
    return {"unit": "artist", "source": row.get("source"), "ref": row.get("ref"),
            "name": row.get("name") or "", "hint": row.get("hint") or "",
            "releases": row.get("releases"), "listeners": row.get("listeners"),
            "imageUrl": _image(row)}


def _album_row(row: dict) -> dict:
    return {"unit": "album", "source": row.get("source"), "ref": row.get("ref"),
            "title": row.get("title") or "", "artist": row.get("artist") or "",
            "kind": row.get("kind"), "tracks": row.get("tracks"),
            "imageUrl": _image(row)}


def _track_row(row: dict) -> dict:
    return {"unit": "track", "source": row.get("source"),
            "artist": row.get("artist") or "", "title": row.get("title") or "",
            "album": row.get("album") or "", "year": row.get("year"),
            "duration": row.get("duration"),
            "sources": sorted(row.get("sources") or []),
            "imageUrl": _image(row)}


@router.post("/add")
def add_route(unit: str = Body(..., embed=True),
              ref: str = Body("", embed=True),
              source: str = Body("deezer", embed=True),
              artist: str = Body("", embed=True),
              title: str = Body("", embed=True),
              album: str = Body("", embed=True),
              year: str = Body("", embed=True),
              duration: float | None = Body(None, embed=True),
              requested_by: str = Body("", embed=True, alias="requestedBy"),
              bulk: bool = Body(False, embed=True),
              x_api_key: str | None = Header(default=None)) -> dict:
    return add(unit, ref, source, artist, title, album, year, duration,
               requested_by, x_api_key, bulk)


def add(unit: str, ref: str = "", source: str = "deezer", artist: str = "",
        title: str = "", album: str = "", year: str = "",
        duration: float | None = None, requested_by: str = "",
        key: str | None = None, bulk: bool = False) -> dict:
    """Add one artist, album or track.

    Returns a `reference` the caller keeps and hands back to `state`. It is
    not a want id for the bulk units: an artist add produces hundreds of wants
    and the thing that has a single state is the job that creates them.

    `bulk` says this is one of many, such as a row of an imported list. Bulk
    wants wait behind their requester's one-at-a-time asks; see
    `worker.due_wants`.
    """
    _authorise(key)
    if unit not in UNITS:
        raise HTTPException(status_code=400, detail=f"unit must be one of {UNITS}")

    conn = db.connect()
    try:
        if unit == "track":
            if not artist.strip() or not title.strip():
                raise HTTPException(
                    status_code=400, detail="A track needs an artist and a title.")
            # One song with its catalogue's album label: matched to an album this artist already
            # has, so a list imported song by song does not become one directory per edition.
            want_id, created = db.add_want(
                conn, artist.strip(), title.strip(), album.strip() or None,
                year.strip() or None, duration, requested_by or None, bulk=bulk,
                match_album=True)
            db.log_event(conn, "added" if created else "already-wanted",
                         f"{artist} - {title}", requested_by or "api")
            row = conn.execute("SELECT status FROM wants WHERE id=?", (want_id,)).fetchone()
            # A new want for a recording already on disk is recorded as had, and nothing is
            # fetched. Said, so a caller charging for asks does not charge for this one.
            in_library = bool(row) and row["status"] == db.STATUS_HAVE
            _nudge()
            return {"version": API_VERSION, "ok": True, "unit": unit,
                    "reference": f"want:{want_id}", "created": created,
                    "inLibrary": in_library,
                    "message": ("Already in the library." if in_library
                                else "Added." if created else "Already on the list.")}

        if not ref.strip():
            raise HTTPException(
                status_code=400, detail=f"An {unit} add needs a catalogue ref.")
        label = (f"everything by {artist or ref}" if unit == "artist"
                 else f"the album {title or ref}")
        job_id = db.add_job(conn, unit, ref.strip(), source, label,
                            requested_by or None, bulk=bulk)
        db.log_event(conn, "queued-add", label, f"{unit} from {source}")
        _nudge()
        return {"version": API_VERSION, "ok": True, "unit": unit,
                "reference": f"job:{job_id}", "created": True,
                "message": f"Queued {label}."}
    finally:
        conn.close()


@router.get("/state")
def state_route(reference: str = Query(...),
                x_api_key: str | None = Header(default=None)) -> dict:
    return state(reference, x_api_key)


def state(reference: str, key: str | None = None) -> dict:
    """How far along one add is.

    `have` and `total` are tracks, for every unit. A single track is one of
    one, which means a caller can report progress the same way whatever was
    asked for.
    """
    _authorise(key)
    kind, _, ident = reference.partition(":")
    conn = db.connect()
    try:
        if kind == "want":
            return _want_state(conn, ident)
        if kind == "job":
            return _job_state(conn, ident)
    finally:
        conn.close()
    raise HTTPException(status_code=400,
                        detail="reference must be want:<id> or job:<id>")


def _want_state(conn, ident: str) -> dict:
    row = conn.execute("SELECT status, last_attempt, retry_after FROM wants WHERE id=?",
                       (ident,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No such want.")
    have = 1 if row["status"] == db.STATUS_HAVE else 0
    return {"version": API_VERSION, "state": row["status"], "have": have,
            "total": 1, "message": want_message(row, time.time())}


#: buskarr's want statuses, said in a way a listener can act on.
_WANT_MESSAGES = {
    db.STATUS_PENDING: "Waiting to be searched for.",
    # Only ever a file queued at a Soulseek peer: the search is over, the download is not.
    db.STATUS_SEARCHING: "Found. Waiting for the download to start.",
    db.STATUS_HAVE: "In the library.",
    db.STATUS_UNAVAILABLE: "No provider has it yet.",
    db.STATUS_FAILED: "The download failed.",
}


def want_message(row, now: float) -> str:
    """A want's status in a sentence, and for one nobody has yet, when it is looked for next.

    Shown to whoever asked for the song, by the request server. "No provider has it" on its own
    read as the end of the matter, when the worker tries again on a lengthening schedule; and a
    want searched before and not yet struck is not waiting for its first search.
    """
    status = row["status"]
    if status == db.STATUS_UNAVAILABLE:
        return f"{_WANT_MESSAGES[status]} {_next_search(row['retry_after'], now)}"
    if status == db.STATUS_PENDING and row["last_attempt"] is not None:
        return "Searched before. Searching again soon."
    return _WANT_MESSAGES.get(status, status)


def _next_search(retry_after, now: float) -> str:
    """When a want is next searched for, in whole days: the worker runs every half hour or so,
    so anything finer would be a promise it does not keep."""
    if retry_after is None or retry_after <= now:
        return "Searching again soon."
    days = math.ceil((retry_after - now) / 86400)
    if days <= 1:
        return "Next search within a day."
    return f"Next search in {days} days."


def _job_state(conn, ident: str) -> dict:
    job = conn.execute(
        "SELECT status, label, batch, detail FROM jobs WHERE id=?",
        (ident,)).fetchone()
    if job is None:
        raise HTTPException(status_code=404, detail="No such job.")
    if job["status"] in (db.JOB_QUEUED, db.JOB_RUNNING):
        # No batch exists until the job finishes writing one, so there is
        # genuinely nothing to count yet. Saying "0 of 0" would read as a
        # failed add rather than one that has not started.
        return {"version": API_VERSION, "state": job["status"], "have": 0,
                "total": None,
                "message": ("Queued." if job["status"] == db.JOB_QUEUED
                            else "Adding tracks now.")}
    if job["status"] == db.JOB_ERROR:
        return {"version": API_VERSION, "state": db.JOB_ERROR, "have": 0,
                "total": 0, "message": job["detail"] or "The add failed."}

    counts = conn.execute(
        "SELECT COUNT(*) total, SUM(CASE WHEN status=? THEN 1 ELSE 0 END) have "
        "FROM wants WHERE batch=?", (db.STATUS_HAVE, job["batch"])).fetchone()
    total = int(counts["total"] or 0)
    have = int(counts["have"] or 0)
    return {"version": API_VERSION,
            "state": "have" if total and have >= total else "pending",
            "have": have, "total": total,
            "message": (f"{have} of {total} tracks in the library."
                        if total else "The add produced no tracks.")}


#: The most references one `states` call answers for. A caller with more asks in pages.
MAX_STATES = 1000


@router.post("/states")
def states_route(references: list[str] = Body(..., embed=True),
                 x_api_key: str | None = Header(default=None)) -> dict:
    return states(references, x_api_key)


def states(references: list[str], key: str | None = None) -> dict:
    """`state` for many references at once, on one connection.

    A caller listing somebody's requests used to make one round trip per song,
    which is fine for ten and is minutes for an imported list of thousands. A
    reference that `state` would refuse or not find is left out of the answer
    rather than failing the rest; the caller treats a missing one as unknown.
    """
    _authorise(key)
    if len(references) > MAX_STATES:
        raise HTTPException(
            status_code=400, detail=f"At most {MAX_STATES} references per call.")
    answers: dict[str, dict] = {}
    conn = db.connect()
    try:
        for reference in dict.fromkeys(references):
            kind, _, ident = reference.partition(":")
            try:
                if kind == "want":
                    answers[reference] = _want_state(conn, ident)
                elif kind == "job":
                    answers[reference] = _job_state(conn, ident)
            except HTTPException:
                continue
    finally:
        conn.close()
    return {"version": API_VERSION, "states": answers}


@router.post("/cancel")
def cancel_route(reference: str = Body(..., embed=True),
                 x_api_key: str | None = Header(default=None)) -> dict:
    return cancel(reference, x_api_key)


def cancel(reference: str, key: str | None = None) -> dict:
    """Stop looking for something. Never removes audio already on disk.

    A batch cancel keeps rows the worker has already satisfied and rows it is
    part-way through -- `db.cancel_batch` deletes only what is still pending,
    which is what makes this safe to call while a cycle is running.
    """
    _authorise(key)
    kind, _, ident = reference.partition(":")
    conn = db.connect()
    try:
        if kind == "want":
            cur = conn.execute(
                "DELETE FROM wants WHERE id=? AND status IN (?,?)",
                (ident, db.STATUS_PENDING, db.STATUS_UNAVAILABLE))
            conn.commit()
            return {"version": API_VERSION, "removed": cur.rowcount > 0,
                    "message": ("Stopped looking for it." if cur.rowcount
                                else "It was already downloaded; nothing removed.")}
        if kind == "job":
            job = conn.execute("SELECT batch FROM jobs WHERE id=?",
                               (ident,)).fetchone()
            if job is None:
                raise HTTPException(status_code=404, detail="No such job.")
            if not job["batch"]:
                # Queued or running: there are no wants to cancel yet. Deleting
                # the job row is the whole of it.
                cur = conn.execute("DELETE FROM jobs WHERE id=? AND status=?",
                                   (ident, db.JOB_QUEUED))
                conn.commit()
                return {"version": API_VERSION, "removed": cur.rowcount > 0,
                        "message": ("Removed from the queue." if cur.rowcount
                                    else "It has already started; let it finish.")}
            removed, kept = db.cancel_batch(conn, job["batch"])
            return {"version": API_VERSION, "removed": removed > 0,
                    "message": f"Stopped looking for {removed} tracks. "
                               f"{kept} already downloaded were kept."}
    finally:
        conn.close()
    raise HTTPException(status_code=400,
                        detail="reference must be want:<id> or job:<id>")
