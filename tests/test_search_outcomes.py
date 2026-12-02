"""A search every provider answered with nothing is a miss; one a provider could not answer is not.

2026-12-02: seven wants were being searched every hour, five of them asked for in August. Each
search came back with no candidates at all, which the worker counted as "empty": tried again
within the hour, no strike. That was meant for a provider that could not be asked, but every
provider answered "no results" for that too, so the two looked the same and a song nobody had was
never struck. The ones never struck showed "Waiting to be searched for", searched hourly for weeks.

Now a provider that cannot be asked says so (`providers.SearchFailed`), and only that, or no
provider asked at all, keeps the hourly retry. And what a want's state says to whoever asked for
it includes when it is looked for next.
"""
import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from buskarr import db, providers, worker  # noqa: E402

bad = 0


def check(label, ok, detail=""):
    global bad
    if not ok:
        bad += 1
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{('  — ' + detail) if detail else ''}")


class Answers:
    """A provider whose search answers with the given candidates, or raises the given error."""
    quality_hint = "test"

    def __init__(self, name, found=None, error=None):
        self.name = name
        self.found = found or []
        self.error = error
        self.asked = 0

    def search(self, want):
        self.asked += 1
        if self.error:
            raise self.error
        return list(self.found)

    def fetch(self, candidate, dest_dir):
        raise AssertionError("nothing here should be fetched")


def entries(*provs):
    return [{"name": p.name, "provider": p, "available": True, "healthy": True, "detail": ""}
            for p in provs]


worker.log = lambda *a: None
providers._log = lambda *a: None

with tempfile.TemporaryDirectory() as d:
    conn = db.init(os.path.join(d, "t.db"))
    wid, _ = db.add_want(conn, "Taylor Swift", "Wildest Dreams (Somebody's Bootleg Edit)",
                         None, None, 240.0, "someone")
    want = conn.execute("SELECT * FROM wants WHERE id=?", (wid,)).fetchone()

    print("=== what one attempt comes to ===")
    outcome = worker.attempt(conn, want, entries(Answers("soulseek"), Answers("youtube")))
    check("every provider answering with nothing is a miss", outcome == "unavailable", outcome)

    outcome = worker.attempt(conn, want, entries(
        Answers("soulseek"), Answers("youtube", error=providers.SearchFailed("youtube: exit 1"))))
    check("a provider that could not be asked leaves nothing known", outcome == "empty", outcome)

    outcome = worker.attempt(conn, want, entries(Answers("youtube", error=OSError("reset"))))
    check("so does one that failed some other way", outcome == "empty", outcome)

    outcome = worker.attempt(conn, want, [])
    check("and asking no provider at all", outcome == "empty", outcome)

    stranger = {"provider": "youtube", "id": "x", "title": "Something Else Entirely",
                "artist": "Nobody", "duration": 30.0, "codec": "aac", "bitrate": 128000}
    outcome = worker.attempt(conn, want, entries(Answers("youtube", found=[stranger])))
    check("candidates that were all turned down are a miss, as before",
          outcome == "unavailable", outcome)

    print("\n=== what a cycle does with the want ===")
    found_nothing = [Answers("soulseek"), Answers("youtube")]
    worker.providers.enabled = lambda: entries(*found_nothing)
    worker.ready = lambda provs: provs
    worker.run_jobs = lambda conn: None
    worker.run_harvest = lambda conn: None
    worker.run_grabs = lambda conn: None
    before = time.time()
    worker.cycle(conn)
    row = conn.execute("SELECT * FROM wants WHERE id=?", (wid,)).fetchone()
    check("struck", (row["status"], row["strikes"]) == (db.STATUS_UNAVAILABLE, 1),
          f"{row['status']} strike {row['strikes']}")
    check("and not looked at again for a day",
          row["retry_after"] >= before + worker.backoff(1) - 5, str(row["retry_after"] - before))
    check("its note says so", (row["note"] or "").startswith("no provider had it (strike 1"),
          str(row["note"]))

    other, _ = db.add_want(conn, "An Act", "A Song", None, None, 200.0, "someone")
    found_nothing[1].error = providers.SearchFailed("youtube: exit 1")
    before = time.time()
    worker.cycle(conn)
    row = conn.execute("SELECT * FROM wants WHERE id=?", (other,)).fetchone()
    check("a search a provider could not answer strikes nothing",
          (row["status"], row["strikes"]) == (db.STATUS_PENDING, 0),
          f"{row['status']} strike {row['strikes']}")
    check("and is tried again within the hour",
          row["retry_after"] <= before + worker.EMPTY_COOLDOWN + 5, str(row["retry_after"] - before))

print("\n=== YouTube tells no results from a search that failed ===")
youtube = providers.YouTube()
ran = []


def answering(code, out="", err=""):
    def run(cmd, **kwargs):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, code, out, err)
    return run


saved_run = providers.subprocess.run
try:
    providers.subprocess.run = answering(0)
    check("nothing printed, exit 0: no results", youtube.search({"artist": "A", "title": "B"}) == [])

    providers.subprocess.run = answering(1, err="ERROR: Sign in to confirm you're not a bot")
    try:
        youtube.search({"artist": "A", "title": "B"})
        check("nothing printed, exit 1: the search failed", False, "returned instead of raising")
    except providers.SearchFailed:
        check("nothing printed, exit 1: the search failed", True)

    providers.subprocess.run = answering(
        1, out="abc123\t241\tAn Act - Topic\tA Song\n", err="ERROR: [youtube] zzz: Video unavailable")
    found = youtube.search({"artist": "An Act", "title": "A Song"})
    check("one result it could not read among others: the others are candidates",
          [c["id"] for c in found] == ["abc123"], str(found))
finally:
    providers.subprocess.run = saved_run

print("\n=== what a want's state says to whoever asked for it ===")
from buskarr import api  # noqa: E402

now = time.time()


def said(status, last_attempt=None, retry_after=None):
    return api.want_message(
        {"status": status, "last_attempt": last_attempt, "retry_after": retry_after}, now)


cases = [
    ("never searched", said(db.STATUS_PENDING), "Waiting to be searched for."),
    ("searched, a provider could not answer", said(db.STATUS_PENDING, last_attempt=now - 60),
     "Searched before. Searching again soon."),
    ("nobody has it, next try in 13 and a bit days",
     said(db.STATUS_UNAVAILABLE, now - 86400, now + 13.3 * 86400),
     "No provider has it yet. Next search in 14 days."),
    ("nobody has it, next try in hours", said(db.STATUS_UNAVAILABLE, now - 60, now + 3600),
     "No provider has it yet. Next search within a day."),
    ("nobody has it, next try due", said(db.STATUS_UNAVAILABLE, now - 86400, now - 60),
     "No provider has it yet. Searching again soon."),
    ("queued at a peer", said(db.STATUS_SEARCHING, now - 60),
     "Found. Waiting for the download to start."),
    ("had", said(db.STATUS_HAVE, now - 60), "In the library."),
]
for label, got, expected in cases:
    check(label, got == expected, f"got {got!r}")

print(f"\n{bad} failure(s)")
sys.exit(1 if bad else 0)
