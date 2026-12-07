"""Idea rounds and prototype rounds (DESIGN.md §4.1–4.2).

A round moves through phases; time-based moves happen lazily in `advance()`, which every round page and every
worker poll calls:

    ideas        players post one-line game ideas (one per round) and upvote others
    prototyping  the top 3 ideas on the board are built from evolvia-template by the build worker
    voting       players play the prototypes and vote for one (only after a milestone in that prototype)
    creating     the winner waits for the worker to create its repo evolvia-<slug>
    closed       the winner is a game (`game` is set), or nothing could be built

The idea board is shared by all rounds: ideas that don't win stay open and can win a later round.

A "pitch" (rounds.kind = 'pitch') is the "+" on the home page: a player with enough lifetime XP (settings.new_game_xp) proposes a new
game on their own. It skips the idea board and the vote: prototyping -> creating -> closed, so a pitch that builds
becomes a game.
"""

import os
import re
from datetime import UTC, datetime, timedelta

from . import db, settings, xp

PROTOTYPES_REPO = os.environ.get("PROTOTYPES_REPO", "ATA-Warsaw/evolvia-prototypes")
GAMES_OWNER = os.environ.get("GAMES_OWNER", "ATA-Warsaw")
TOP = 3
PROTOTYPE_WIN = 50
ACTIVE = ("ideas", "prototyping", "voting", "creating", "publishing")
# The "+" card's limits (new_games, new_game_xp, new_game_days) are guardrails in settings.py, changed on /admin.

# An idea's votes: weighted (a Curator's vote counts double).
IDEA_VOTES = "(SELECT COALESCE(SUM(weight), 0) FROM idea_votes WHERE idea = i.id)"


def parse(at: str | None) -> datetime | None:
    return datetime.fromisoformat(at) if at else None


def later(hours: float) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat(timespec="seconds")


def active(conn):
    """The running idea round (pitches run alongside it and are not rounds for the players)."""
    return conn.execute(f"SELECT * FROM rounds WHERE status IN {ACTIVE} AND kind = 'round' ORDER BY id DESC LIMIT 1").fetchone()


def proposal_status(conn, login: str | None, admin: bool) -> dict:
    """May this player propose a new game now? {"ok", "reason", "xp", "need"}."""
    need, days = settings.get(conn, "new_game_xp"), settings.get(conn, "new_game_days")
    out = {"ok": False, "reason": "", "xp": 0, "need": max(need, 1)}
    if not admin and not settings.get(conn, "new_games"):
        out["reason"] = "New games are paused for now. Play the games and suggest what comes next."
        return out
    if not login:
        out["reason"] = f"Sign in, play the games and collect {need} XP to propose a game of your own."
        return out
    out["xp"] = xp.totals(conn, login)["lifetime"]
    if not admin and out["xp"] < need:
        out["reason"] = f"Collect {need} XP in the games to unlock this. You have {out['xp']}."
    elif conn.execute(f"SELECT 1 FROM rounds WHERE kind = 'pitch' AND opened_by = ? AND status IN {ACTIVE}", (login,)).fetchone():
        out["reason"] = "Your new game is being built. You can propose the next one when it is done."
    else:
        last = conn.execute("SELECT created_at FROM rounds WHERE kind = 'pitch' AND opened_by = ? AND winner IS NOT NULL "
                            "ORDER BY id DESC LIMIT 1", (login,)).fetchone()
        free = parse(last["created_at"]) + timedelta(days=days) if last else None
        if not admin and free and free > datetime.now(UTC):
            out["reason"] = f"One new game every {days} days. You can propose the next one on {free:%d %b}."
        else:
            out["ok"] = True
    return out


def propose(conn, login: str, title: str, body: str = "") -> int:
    """Start a pitch: the idea goes straight to the builder, no vote."""
    now = db.now()
    rid = conn.execute("INSERT INTO rounds (title, status, opened_by, ideas_end, vote_hours, kind, created_at) "
                       "VALUES (?, 'prototyping', ?, ?, 0, 'pitch', ?)", (title, login, now, now)).lastrowid
    iid = conn.execute("INSERT INTO ideas (round, login, title, body, status, proto_round, build_note, created_at, updated_at) "
                       "VALUES (?, ?, ?, ?, 'queued', ?, 'Waiting for the builder', ?, ?)",
                       (rid, login, title, body, rid, now, now)).lastrowid
    db.emit(conn, "GameProposed", login, round=rid, idea=iid, title=title)
    db.emit(conn, "PrototypeRequested", "system", round=rid, idea=iid, title=title, author=login)
    return rid


def pitches(conn, login: str | None = None):
    """New games being made from pitches, plus the viewer's own pitches that failed in the last week."""
    week = (datetime.now(UTC) - timedelta(days=7)).isoformat(timespec="seconds")
    return conn.execute(
        f"SELECT r.id, r.status, r.opened_by, r.note, i.title, i.status AS idea_status, i.build_note, i.game_name "
        f"FROM rounds r JOIN ideas i ON i.proto_round = r.id WHERE r.kind = 'pitch' "
        f"AND (r.status IN {ACTIVE} OR (r.status = 'closed' AND r.winner IS NULL AND r.opened_by = ? AND r.created_at > ?)) "
        f"ORDER BY r.id", (login or "", week)).fetchall()


def can_open(conn, login: str | None, admin: bool) -> bool:
    """Piotr (admins) and players at Architect level or higher (DESIGN.md §10.3)."""
    return bool(login) and (admin or xp.totals(conn, login)["level_no"] >= 4)


def open_round(conn, login: str, title: str, idea_hours: float, vote_hours: float) -> int:
    rid = conn.execute(
        "INSERT INTO rounds (title, status, opened_by, ideas_end, vote_hours, created_at) VALUES (?, 'ideas', ?, ?, ?, ?)",
        (title, login, later(idea_hours), vote_hours, db.now())).lastrowid
    db.emit(conn, "IdeaRoundOpened", login, round=rid, title=title, ideas_end=later(idea_hours))
    return rid


def board(conn, login: str | None = None):
    """Open ideas on the shared board, most votes first."""
    return conn.execute(
        f"SELECT i.*, {IDEA_VOTES} AS votes, EXISTS(SELECT 1 FROM idea_votes WHERE idea = i.id AND login = ?) AS voted "
        "FROM ideas i WHERE i.status = 'open' ORDER BY votes DESC, i.id", (login or "",)).fetchall()


def prototypes(conn, rid: int, login: str | None = None):
    """The ideas prototyped in this round, with their prototype game, version and vote count."""
    return conn.execute(
        "SELECT i.*, g.main_version AS proto_version, "
        "(SELECT COUNT(*) FROM proto_votes WHERE round = ? AND idea = i.id) AS proto_votes, "
        "(SELECT COUNT(DISTINCT login) FROM sessions WHERE version = g.main_version) AS players, "
        "EXISTS(SELECT 1 FROM milestones WHERE login = ? AND version = g.main_version) AS reached "
        "FROM ideas i LEFT JOIN games g ON g.slug = i.proto_game WHERE i.proto_round = ? ORDER BY i.id",
        (rid, login or "", rid)).fetchall()


def close_ideas(conn, r) -> None:
    """End the idea phase: the top 3 open ideas on the board go to prototyping."""
    top = conn.execute(f"SELECT i.*, {IDEA_VOTES} AS votes FROM ideas i WHERE i.status = 'open' "
                       "ORDER BY votes DESC, i.id LIMIT ?", (TOP,)).fetchall()
    if not top:
        conn.execute("UPDATE rounds SET status = 'closed', note = 'No ideas were posted.' WHERE id = ?", (r["id"],))
        db.emit(conn, "IdeaRoundClosed", "system", round=r["id"], top=[])
        return
    for i in top:
        conn.execute("UPDATE ideas SET status = 'queued', proto_round = ?, build_note = 'Waiting for the builder', "
                     "updated_at = ? WHERE id = ?", (r["id"], db.now(), i["id"]))
        db.emit(conn, "PrototypeRequested", "system", round=r["id"], idea=i["id"], title=i["title"], author=i["login"])
    conn.execute("UPDATE rounds SET status = 'prototyping' WHERE id = ?", (r["id"],))
    db.emit(conn, "IdeaRoundClosed", "system", round=r["id"],
            top=[{"idea": i["id"], "title": i["title"], "votes": i["votes"]} for i in top])


def slug_for(conn, name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30].strip("-") or "game"
    slug, n = base, 2
    while conn.execute("SELECT 1 FROM games WHERE slug = ?", (slug,)).fetchone():
        slug, n = f"{base}-{n}", n + 1
    return slug


def close_voting(conn, r) -> None:
    """End the prototype vote: the most-voted prototype wins (ties: the older idea). The rest go back to the board."""
    built = [p for p in prototypes(conn, r["id"]) if p["status"] == "built"]
    winner = max(built, key=lambda p: (p["proto_votes"], -p["id"])) if built else None
    pitch = r["kind"] == "pitch"
    for p in prototypes(conn, r["id"]):
        if not pitch and p["status"] in ("built", "failed") and (not winner or p["id"] != winner["id"]):
            conn.execute("UPDATE ideas SET status = 'open', updated_at = ? WHERE id = ?", (db.now(), p["id"]))
    if not winner:
        note = "No prototype could be built."
        if pitch:
            why = conn.execute("SELECT build_note FROM ideas WHERE proto_round = ?", (r["id"],)).fetchone()
            note = f"The builder could not make it: {why['build_note'] if why else ''}".strip()[:300]
        conn.execute("UPDATE rounds SET status = 'closed', note = ? WHERE id = ?", (note, r["id"]))
        return
    slug = slug_for(conn, winner["game_name"] or winner["title"])
    conn.execute("UPDATE ideas SET status = 'won', updated_at = ? WHERE id = ?", (db.now(), winner["id"]))
    conn.execute("UPDATE rounds SET status = 'creating', winner = ?, game = ?, note = 'Creating the game repository' "
                 "WHERE id = ?", (winner["id"], slug, r["id"]))
    db.emit(conn, "PrototypeVoted", "system", round=r["id"], winner=winner["id"], votes=winner["proto_votes"], game=slug)
    xp.award(conn, winner["login"], PROTOTYPE_WIN, "prototype", game=winner["proto_game"], version=winner["proto_version"])


def advance(conn) -> None:
    """Move the active round, and every running pitch, on when its time is up or its prototypes are done."""
    for r in conn.execute(f"SELECT * FROM rounds WHERE status IN {ACTIVE} ORDER BY id").fetchall():
        advance_one(conn, r)


def advance_one(conn, r) -> None:
    now = datetime.now(UTC)
    if r["status"] == "ideas" and parse(r["ideas_end"]) <= now:
        close_ideas(conn, r)
    elif r["status"] == "prototyping":
        busy = conn.execute("SELECT COUNT(*) FROM ideas WHERE proto_round = ? AND status IN ('queued', 'building')",
                            (r["id"],)).fetchone()[0]
        if not busy:
            if r["kind"] == "pitch":   # no vote: a built pitch becomes a game
                close_voting(conn, r)
            elif conn.execute("SELECT 1 FROM ideas WHERE proto_round = ? AND status = 'built'", (r["id"],)).fetchone():
                conn.execute("UPDATE rounds SET status = 'voting', vote_end = ? WHERE id = ?", (later(r["vote_hours"]), r["id"]))
            else:
                close_voting(conn, r)
    elif r["status"] == "voting" and parse(r["vote_end"]) <= now:
        close_voting(conn, r)


def force_next(conn, r) -> None:
    """Admin: end the current phase now."""
    if r["status"] == "ideas":
        close_ideas(conn, r)
    elif r["status"] == "voting":
        close_voting(conn, r)
