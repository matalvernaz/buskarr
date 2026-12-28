"""Which providers one attempt at a want passes over.

Today that is one case: Soulseek, once, for a want whose last Soulseek peer queued it and never
sent it. It lives apart from worker.py so that attempt() only has to ask.
"""

# How the worker's stale reaper starts the note on a want it sends back from a Soulseek peer that
# never delivered. peer_never_delivered() reads it back, so both use this one spelling.
PEER_TIMED_OUT = "peer queue timed out"


def peer_never_delivered(want):
    """Whether the stale reaper just sent this want back from a Soulseek peer that never sent it."""
    return (want["provider"] == "soulseek"
            and (want["note"] or "").startswith(PEER_TIMED_OUT))


def providers_to_skip(conn, want):
    """The providers this attempt passes over: Soulseek, once, when its last peer never delivered.

    Otherwise Soulseek is asked first again, queues at another peer that may never send either,
    and the want can wait out SEARCH_STALE after SEARCH_STALE without YouTube ever being tried.
    The note changes with this attempt, so the skip does not stick.
    """
    if not peer_never_delivered(want):
        return set()
    # Written now, not left to the outcome: an "empty" result keeps the note, and the skip
    # would then hold for every attempt after this one.
    conn.execute("UPDATE wants SET note=? WHERE id=?",
                 ("trying other providers: a Soulseek peer never delivered", want["id"]))
    conn.commit()
    return {"soulseek"}
