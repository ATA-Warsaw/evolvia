"""Evolvia platform: GitHub login, games in a sandboxed frame, milestones, "What if…?" suggestions and votes.

One app, two addresses:
- BASE_URL (evolvia.atabuilderslab.pl): pages, login, API. Has the session cookie.
- PLAY_URL (evolvia-play.atabuilderslab.pl): only the static files of game versions. No cookies, strict CSP,
  shown inside a sandboxed iframe, so AI-written game code can never reach the platform or the player's session.
"""

import csv
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer
from starlette.middleware.sessions import SessionMiddleware

from . import db, rounds, settings, xp
from .versions import install, version_dir

CLIENT_ID = os.environ.get("GITHUB_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("GITHUB_CLIENT_SECRET", "")
BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
PLAY_URL = os.environ.get("PLAY_URL", "http://localhost:8000").rstrip("/")
PLAY_HOST = urlsplit(PLAY_URL).netloc
ADMINS = {a.strip().lower() for a in os.environ.get("ADMIN_LOGINS", "").split(",") if a.strip()}
WORKER_TOKEN = os.environ.get("WORKER_TOKEN", "")
# Claude picks ideas by itself: the top-voted open idea with at least auto_build_min_votes votes, at most
# auto_builds_per_day automatic builds per game. Both are guardrails in settings.py, changed on /admin.
SECRET = os.environ.get("SESSION_SECRET") or secrets.token_hex(32)
# Only signed-in players get a play link: the game page is opened with a short-lived signed ticket.
TICKETS = URLSafeTimedSerializer(SECRET, salt="play-ticket")
TICKET_MAX_AGE = 12 * 3600

db.init()
HERE = Path(__file__).parent
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
templates = Jinja2Templates(directory=HERE / "templates")
# Cache-busting for /static: the hash of the files changes with every deploy that touches them.
ASSET_VERSION = hashlib.sha256(b"".join(f.read_bytes() for f in sorted((HERE / "static").glob("*")))).hexdigest()[:10]
templates.env.globals["asset_version"] = ASSET_VERSION


def strip_what_if(text: str) -> str:
    """Players often type "What if ..." into a box that already says "What if": keep it once."""
    return re.sub(r"^\s*what\s+if\b[\s,:.…-]*", "", text or "", flags=re.IGNORECASE)


templates.env.filters["idea"] = strip_what_if


# ---------- the play address: static game files only ----------

@app.middleware("http")
async def split_hosts(request: Request, call_next):
    host = request.headers.get("host", "")
    if host == PLAY_HOST:
        return serve_game_file(request)
    response = await call_next(request)
    h = response.headers
    h.setdefault(
        "Content-Security-Policy",
        f"default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
        f"frame-src {PLAY_URL}; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    )
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    return response


def serve_game_file(request: Request) -> Response:
    """GET /v/<version>/<path> on the play host. Nothing else exists there; no cookies are ever set."""
    parts = request.url.path.strip("/").split("/", 2)
    if request.method not in ("GET", "HEAD") or len(parts) < 2 or parts[0] != "v":
        return Response("Not found", 404)
    vid, rel = parts[1], (parts[2] if len(parts) == 3 else "index.html")
    base = version_dir(vid).resolve()
    path = (base / rel).resolve()
    if not str(path).startswith(str(base) + os.sep) or not path.is_file():
        return Response("Not found", 404)
    if rel == "index.html":  # the entry page needs a ticket the platform gives only to signed-in players
        try:
            if TICKETS.loads(request.query_params.get("t", ""), max_age=TICKET_MAX_AGE) != vid:
                raise BadSignature("wrong version")
        except BadSignature:
            return Response("Sign in on Evolvia to play.", 403)
    headers = {
        # The frame is sandboxed without allow-same-origin, so its origin is opaque: module scripts need CORS.
        "Access-Control-Allow-Origin": "*",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            f"connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors {BASE_URL}"
        ),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "public, max-age=3600",
    }
    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if path.suffix == ".js":
        media = "text/javascript"
    return FileResponse(path, media_type=media, headers=headers)


# Sessions: the play host never touches request.session, so no cookie is ever set there (and the browser
# never sends the platform cookie to a different host).
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET,
    https_only=BASE_URL.startswith("https"),
    same_site="lax",
    max_age=30 * 24 * 3600,
)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


# ---------- helpers ----------

def me(request: Request) -> str | None:
    login = request.session.get("login")
    if login and not is_admin(login):
        with db.connect() as conn:
            r = settings.restriction(conn, login)
        if r and r["level"] == "banned":
            request.session.clear()
            return None
    return login


def idea_block(conn, login: str | None) -> str | None:
    """Why this player cannot post an idea right now (guardrails from /admin), or None. Admins are never blocked."""
    if not login or is_admin(login):
        return None
    r = settings.restriction(conn, login)
    if r:
        return "Your account can play, but not post ideas or vote right now." + (f" Reason: {r['reason']}" if r["reason"] else "")
    if settings.get(conn, "ideas_paused"):
        return "New ideas are paused for now. You can still play and vote."
    cap = settings.get(conn, "open_ideas_max")
    if cap:
        n = conn.execute("SELECT COUNT(*) FROM suggestions WHERE login = ? AND status = 'open'", (login,)).fetchone()[0]
        if n >= cap:
            return f"You have {n} ideas waiting for votes. Post a new one when some of them are built or rejected."
    return None


def need_idea_ok(conn, login: str, *texts: str) -> None:
    why = idea_block(conn, login)
    if why:
        raise HTTPException(403, why)
    word = None if is_admin(login) else settings.blocked_word(conn, *texts)
    if word:
        db.emit(conn, "AdminIdeaBlocked", login, word=word, text=" ".join(texts)[:300])
        conn.commit()   # keep the log entry: the HTTPException below would roll the transaction back
        raise HTTPException(400, "This idea uses a word that is not allowed on Evolvia. Please rephrase it.")


def need_vote_ok(conn, login: str) -> None:
    if not is_admin(login) and settings.restriction(conn, login):
        raise HTTPException(403, "Your account can play, but not post ideas or vote right now.")


def need_login(request: Request) -> str:
    login = me(request)
    if not login:
        raise HTTPException(401, "Sign in with GitHub first")
    return login


def is_admin(login: str | None) -> bool:
    return bool(login) and login.lower() in ADMINS


def version_row(conn, vid: str):
    v = conn.execute("SELECT * FROM versions WHERE id = ?", (vid,)).fetchone()
    if not v:
        raise HTTPException(404, "No such version")
    return v


# ---------- merged versions are retired: hidden, their page forwards to the merged version ----------

def merged_into(conn, vid: str) -> list[str]:
    """Every version retired (directly or through earlier merges) into vid."""
    out, todo = [], [vid]
    while todo:
        rows = [r["id"] for r in conn.execute("SELECT id FROM versions WHERE retired_into = ?", (todo.pop(),))]
        out += [r for r in rows if r not in out]
        todo += rows
    return out


def final_version(conn, vid: str) -> str:
    """Follow retired_into to the version that is shown now."""
    seen = set()
    while vid not in seen:
        seen.add(vid)
        r = conn.execute("SELECT retired_into FROM versions WHERE id = ?", (vid,)).fetchone()
        if not r or not r["retired_into"]:
            return vid
        vid = r["retired_into"]
    return vid


def retire_merged(conn, game: str, merged: str, sources: list[str], actor: str = "worker") -> None:
    """After a merge: hide the versions that went into it. Main moves to the merged version if it was one of them,
    and open ideas on them move to the merged version. Git branches stay as history."""
    sources = [x for x in sources if x != merged]
    if not sources:
        return
    marks = ",".join("?" * len(sources))
    conn.execute(f"UPDATE versions SET retired_into = ? WHERE game = ? AND id IN ({marks}) AND retired_into IS NULL",
                 (merged, game, *sources))
    g = conn.execute("SELECT main_version FROM games WHERE slug = ?", (game,)).fetchone()
    if g and g["main_version"] in sources:
        conn.execute("UPDATE games SET main_version = ? WHERE slug = ?", (merged, game))
        db.emit(conn, "VersionPromoted", actor, game=game, version=merged, reason="the main version was merged into it")
    conn.execute(f"UPDATE suggestions SET base_version = ? WHERE game = ? AND status = 'open' AND merge_versions IS NULL "
                 f"AND base_version IN ({marks})", (merged, game, *sources))
    for s in conn.execute("SELECT id, merge_versions FROM suggestions WHERE game = ? AND status = 'open' AND merge_versions IS NOT NULL",
                          (game,)).fetchall():
        old = json.loads(s["merge_versions"])
        new = list(dict.fromkeys(merged if x in sources else x for x in old))
        if new == old:
            continue
        if len(new) < 2:
            set_status(conn, s["id"], "rejected", "These versions were already merged.")
        else:
            conn.execute("UPDATE suggestions SET merge_versions = ?, base_version = ? WHERE id = ?", (json.dumps(new), new[0], s["id"]))
    db.emit(conn, "VersionsRetired", actor, game=game, merged_into=merged, versions=sources)


def retire_existing_merges() -> None:
    """One-off for merges made before retiring existed; harmless to run again."""
    with db.connect() as conn:
        for m in conn.execute("SELECT * FROM merges WHERE status = 'live' AND result_version IS NOT NULL").fetchall():
            if conn.execute("SELECT 1 FROM versions WHERE retired_into IS NULL AND id IN (SELECT value FROM json_each(?))",
                            (m["versions"],)).fetchone():
                retire_merged(conn, m["game"], m["result_version"], json.loads(m["versions"]), actor="system")


def eligible(conn, login: str | None, vid: str) -> bool:
    """A player may suggest and vote on a version after reaching a milestone in it or in its parent."""
    if not login:
        return False
    v = conn.execute("SELECT parent FROM versions WHERE id = ?", (vid,)).fetchone()
    ids = [vid] + ([v["parent"]] if v and v["parent"] else []) + merged_into(conn, vid)
    q = f"SELECT 1 FROM milestones WHERE login = ? AND version IN ({','.join('?' * len(ids))}) LIMIT 1"
    return conn.execute(q, (login, *ids)).fetchone() is not None


# A suggestion's votes: the author's level bonus plus every vote's weight (a Curator's vote counts double).
VOTES = "(s.bonus_votes + (SELECT COALESCE(SUM(weight), 0) FROM votes WHERE suggestion = s.id))"


def eligible_any(conn, login: str | None, vids: list[str]) -> bool:
    return any(eligible(conn, login, v) for v in vids)


def merge_list(row) -> list[str]:
    return json.loads(row["merge_versions"]) if row["merge_versions"] else []


def suggestions_left(conn, login: str) -> int:
    """Ideas per day come from the level (DESIGN.md §10.3). Everyone gets at least 1 per day; the milestone
    check is separate."""
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
    used = conn.execute("SELECT COUNT(*) FROM suggestions WHERE login = ? AND created_at >= ?", (login, since)).fetchone()[0]
    per_day = min(xp.totals(conn, login)["per_day"], settings.get(conn, "ideas_per_day_max"))
    return max(0, per_day - used)


def page(request: Request, name: str, **ctx) -> HTMLResponse:
    login = me(request)
    my_xp = None
    if login:
        with db.connect() as conn:
            my_xp = xp.totals(conn, login)
    return templates.TemplateResponse(request, name, {"me": login, "is_admin": is_admin(login), "my_xp": my_xp, **ctx})


# ---------- pages ----------

@app.get("/health")
def health():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    with db.connect() as conn:
        games = [{**dict(g), "thumb": has_thumb(g["main_version"] or "")} for g in conn.execute(
            "SELECT g.*, (SELECT COUNT(*) FROM versions v WHERE v.game = g.slug AND v.retired_into IS NULL) AS versions, "
            "(SELECT COUNT(*) FROM suggestions s WHERE s.game = g.slug AND s.status = 'open') AS open_suggestions "
            "FROM games g WHERE g.kind = 'game' ORDER BY g.created_at")]
        rounds.advance(conn)
        current = rounds.active(conn)
        login = me(request)
        proposal = rounds.proposal_status(conn, login, is_admin(login))
        pitches = rounds.pitches(conn, login)
    return page(request, "home.html", games=games, current=current, proposal=proposal, pitches=pitches)


@app.post("/games/new")
def game_propose(request: Request, title: str = Form(...), body: str = Form("")):
    """The "+" on the home page: a player with enough XP proposes a new game. No vote: the builder makes it."""
    login = need_login(request)
    title, body = " ".join(title.split())[:140], body.strip()[:1000]
    title = re.sub(r"^\s*a\s+game\s+where\s+", "", title, flags=re.IGNORECASE)
    if len(title) < 5:
        raise HTTPException(400, "Describe your game in at least a few words")
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        status = rounds.proposal_status(conn, login, is_admin(login))
        if not status["ok"]:
            raise HTTPException(403, status["reason"])
        need_idea_ok(conn, login, title, body)
        rounds.propose(conn, login, title, body)
    return RedirectResponse("/#new-game", status_code=303)


@app.get("/g/{slug}", response_class=HTMLResponse)
def game_home(request: Request, slug: str):
    """A game's home is its tree of branches: players pick where to play, grow or merge."""
    return game_tree(request, slug)


@app.get("/g/{slug}/main")
def game_main(slug: str):
    with db.connect() as conn:
        g = conn.execute("SELECT main_version FROM games WHERE slug = ?", (slug,)).fetchone()
    if not g or not g["main_version"]:
        raise HTTPException(404, "No such game")
    return RedirectResponse(f"/g/{slug}/v/{g['main_version']}", status_code=302)


@app.get("/g/{slug}/v/{vid}", response_class=HTMLResponse)
def game_version(request: Request, slug: str, vid: str):
    login = me(request)
    with db.connect() as conn:
        game = conn.execute("SELECT * FROM games WHERE slug = ?", (slug,)).fetchone()
        v = version_row(conn, vid)
        if not game or v["game"] != slug:
            raise HTTPException(404, "No such game version")
        if v["retired_into"]:  # merged into a newer version: show that one
            return RedirectResponse(f"/g/{slug}/v/{final_version(conn, vid)}", status_code=302)
        can_vote_here = eligible(conn, login, vid)
        mine = {r["milestone"] for r in conn.execute(
            "SELECT milestone FROM milestones WHERE login = ? AND version = ?", (login, vid))} if login else set()
        suggestions = [{**dict(r), "mv": merge_list(r)} for r in conn.execute(
            f"SELECT s.*, {VOTES} AS votes, "
            "EXISTS(SELECT 1 FROM votes WHERE suggestion = s.id AND login = ?) AS voted "
            "FROM suggestions s WHERE s.game = ? AND s.status = 'open' ORDER BY votes DESC, s.id",
            (login or "", slug),
        )]
        for x in suggestions:  # who may vote: a milestone in the idea's version, or in any version of a merge idea
            x["can_vote"] = bool(login) and x["login"] != login and not x["voted"] and (
                eligible_any(conn, login, x["mv"]) if x["mv"] else (x["base_version"] == vid and can_vote_here))
        builds = conn.execute(
            f"SELECT s.*, {VOTES} AS votes FROM suggestions s "
            "WHERE s.game = ? AND s.status != 'open' ORDER BY COALESCE(s.updated_at, s.created_at) DESC LIMIT 20",
            (slug,),
        ).fetchall()
        versions = conn.execute("SELECT * FROM versions WHERE game = ? ORDER BY created_at, id", (slug,)).fetchall()
        by_id = {x["id"]: x for x in versions}
        label = {x["id"]: short_label(x["changelog"], x["parent"], x["id"]) for x in versions}
        def shown_parent(x):  # nearest ancestor that was not merged away
            up, seen = x["parent"], set()
            while up in by_id and by_id[up]["retired_into"] and up not in seen:
                seen.add(up)
                up = by_id[up]["parent"]
            return up
        path, cur, seen = [], vid, set()   # from the first version down to this one
        while cur in by_id and cur not in seen:
            seen.add(cur)
            path.insert(0, {"id": cur, "label": label[cur]})
            cur = shown_parent(by_id[cur])
        shown = [x for x in versions if not x["retired_into"]]
        children = [{"id": x["id"], "label": label[x["id"]], "credited_login": x["credited_login"],
                     "thumb": has_thumb(x["id"])} for x in shown if shown_parent(x) == vid]
        others = [{"id": x["id"], "label": label[x["id"]], "thumb": has_thumb(x["id"])} for x in shown if x["id"] != vid]
        links = code_links(game["repo"], v, by_id[v["parent"]]["sha"] if v["parent"] in by_id else None,
                           merges_by_version(conn, slug))
        mine_here = lambda x: x["base_version"] == vid or vid in merge_list(x)  # noqa: E731
        can = eligible(conn, login, vid)
        left = suggestions_left(conn, login) if login else 0
        proto = None
        if game["kind"] == "prototype":
            proto = conn.execute("SELECT r.*, i.title AS idea_title, i.login AS idea_login FROM rounds r "
                                 "JOIN ideas i ON i.proto_game = ? WHERE r.id = ?", (slug, game["round"])).fetchone()
        per_day = min(xp.totals(conn, login)["per_day"], settings.get(conn, "ideas_per_day_max")) if login else 0
        block, auto_votes = idea_block(conn, login), settings.get(conn, "auto_build_min_votes")
        if block:
            left = 0
    builds = [{**dict(b), "mv": merge_list(b)} for b in builds]
    return page(
        request, "game.html", game=game, v=v, milestones=json.loads(v["milestones"]), mine=mine,
        ideas_here=[x for x in suggestions if mine_here(x)], ideas_elsewhere=[x for x in suggestions if not mine_here(x)],
        builds_here=[b for b in builds if mine_here(b)], builds_elsewhere=[b for b in builds if not mine_here(b)],
        builds=builds, path=path, children=children, others=others, label=label.get(vid, vid), links=links,
        versions=versions, eligible=can, left=left, per_day=per_day, proto=proto,
        auto_votes=auto_votes, idea_block=block, play_origin=PLAY_URL,
        frame_src=f"{PLAY_URL}/v/{vid}/index.html?t={TICKETS.dumps(vid)}" if login else None,
    )


# ---------- screenshots of versions (made by the worker in its sandbox) ----------

THUMBS = db.DATA_DIR / "thumbs"
VID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def has_thumb(vid: str) -> bool:
    return (THUMBS / f"{vid}.png").exists()


@app.get("/thumbs/{name}")
def thumb(name: str):
    vid = name.removesuffix(".png")
    if not name.endswith(".png") or not VID_RE.match(vid) or not has_thumb(vid):
        raise HTTPException(404)
    return FileResponse(THUMBS / f"{vid}.png", media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})


@app.get("/api/worker/thumbs/missing")
def thumbs_missing(request: Request, limit: int = 2):
    need_worker(request)
    with db.connect() as conn:
        rows = conn.execute("SELECT v.id, v.sha, g.repo FROM versions v JOIN games g ON g.slug = v.game WHERE v.retired_into IS NULL "
                            "ORDER BY v.created_at DESC, v.id").fetchall()
    out = [dict(r) for r in rows if not has_thumb(r["id"]) and not (THUMBS / f"{r['id']}.failed").exists()]
    return out[:max(1, min(limit, 50))]


@app.post("/api/worker/versions/{vid}/thumb")
async def thumb_upload(request: Request, vid: str):
    need_worker(request)
    data = await request.body()
    if not VID_RE.match(vid) or not data.startswith(PNG_MAGIC) or len(data) > 2_000_000:
        raise HTTPException(400, "send a PNG under 2 MB")
    width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if not (32 <= width <= 4000 and 32 <= height <= 4000):
        raise HTTPException(400, "odd image size")
    with db.connect() as conn:
        version_row(conn, vid)
    THUMBS.mkdir(parents=True, exist_ok=True)
    tmp = THUMBS / f"{vid}.tmp"
    tmp.write_bytes(data)
    tmp.replace(THUMBS / f"{vid}.png")
    (THUMBS / f"{vid}.failed").unlink(missing_ok=True)
    return {"ok": True, "size": [width, height]}


@app.post("/api/worker/versions/{vid}/thumb-failed")
def thumb_failed(request: Request, vid: str):
    need_worker(request)
    if not VID_RE.match(vid):
        raise HTTPException(400)
    THUMBS.mkdir(parents=True, exist_ok=True)
    (THUMBS / f"{vid}.failed").touch()
    return {"ok": True}


def short_label(changelog: str | None, parent: str | None, vid: str) -> str:
    """A few words that name a version for players: the start of its changelog."""
    text = (changelog or "").strip()
    if not parent and (not text or text.lower().startswith("version 0")):
        return "The first version"
    text = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0].rstrip(".!") if text else vid.rsplit("-", 1)[-1]
    return text if len(text) <= 48 else text[:46].rsplit(" ", 1)[0] + "…"


def code_links(repo: str, v, parent_sha: str | None, merge_of: dict[str, int]) -> dict:
    """GitHub links for a version: the code at its commit, what it changed against its parent, and its branch
    (named the way the worker names them: suggestion/<id>-<login>, merge/<id>)."""
    gh = f"https://github.com/{repo}"
    branch = None
    if v["id"] in merge_of:
        branch = f"merge/{merge_of[v['id']]}"
    elif v["suggestion_id"] and v["credited_login"]:
        branch = f"suggestion/{v['suggestion_id']}-{re.sub(r'[^A-Za-z0-9-]', '', v['credited_login'])[:30]}"
    return {"code": f"{gh}/tree/{v['sha']}",
            "changes": f"{gh}/compare/{parent_sha}...{v['sha']}" if parent_sha else f"{gh}/commit/{v['sha']}",
            "branch": branch, "branch_url": f"{gh}/tree/{branch}" if branch else None}


def merges_by_version(conn, slug: str) -> dict[str, int]:
    return {r["result_version"]: r["id"] for r in conn.execute(
        "SELECT id, result_version FROM merges WHERE game = ? AND result_version IS NOT NULL", (slug,))}


def version_tree(conn, slug: str, main: str | None) -> list[dict]:
    """The game's versions as a tree (DESIGN.md §8.1): each node has its children, unique players and
    who reached a milestone. A version whose parent is unknown becomes a root. Oldest children first."""
    rows = conn.execute(
        "SELECT v.*, "
        "(SELECT COUNT(DISTINCT login) FROM sessions WHERE version = v.id) AS players, "
        "(SELECT COUNT(DISTINCT login) FROM milestones WHERE version = v.id) AS finishers "
        "FROM versions v WHERE v.game = ? ORDER BY v.created_at, v.id", (slug,)).fetchall()
    nodes = {r["id"]: {**dict(r), "children": [], "on_main_line": False, "thumb": has_thumb(r["id"]),
                       "label": short_label(r["changelog"], r["parent"], r["id"]),
                       "merged_from": json.loads(r["merged_from"]) if r["merged_from"] else []} for r in rows}
    repo = conn.execute("SELECT repo FROM games WHERE slug = ?", (slug,)).fetchone()["repo"]
    merge_of = merges_by_version(conn, slug)
    for n in nodes.values():
        parent = nodes.get(n["parent"])
        n["links"] = code_links(repo, n, parent["sha"] if parent else None, merge_of)
    for n in nodes.values():   # a branch whose parent was merged away hangs on its nearest shown ancestor
        up, seen = n["parent"], set()
        while up in nodes and nodes[up]["retired_into"] and up not in seen:
            seen.add(up)
            up = nodes[up]["parent"]
        n["shown_parent"] = up
    nodes = {k: n for k, n in nodes.items() if not n["retired_into"]}
    roots = []
    for n in nodes.values():
        (nodes[n["shown_parent"]]["children"] if n["shown_parent"] in nodes else roots).append(n)
    seen, vid = set(), main  # mark the path from the root to the main version
    while vid in nodes and vid not in seen:
        seen.add(vid)
        nodes[vid]["on_main_line"] = True
        vid = nodes[vid]["shown_parent"]
    return roots


@app.get("/g/{slug}/tree", response_class=HTMLResponse)
def game_tree(request: Request, slug: str, here: str = ""):
    with db.connect() as conn:
        game = conn.execute("SELECT * FROM games WHERE slug = ?", (slug,)).fetchone()
        if not game:
            raise HTTPException(404, "No such game")
        roots = version_tree(conn, slug, game["main_version"])
        count = conn.execute("SELECT COUNT(*) FROM versions WHERE game = ? AND retired_into IS NULL", (slug,)).fetchone()[0]
        merges = [{**dict(m), "versions": json.loads(m["versions"])} for m in conn.execute(
            "SELECT * FROM merges WHERE game = ? ORDER BY id DESC LIMIT 10", (slug,))]
        login = me(request)
        can_suggest = bool(login) and game["kind"] == "game" and (is_admin(login) or suggestions_left(conn, login) > 0)
    return page(request, "tree.html", game=game, roots=roots, count=count, here=here, merges=merges,
                can_merge=is_admin(login), can_pick=bool(login) and game["kind"] == "game", can_suggest=can_suggest)


MERGE_MAX = 4


@app.post("/g/{slug}/merge")
async def merge_request(request: Request, slug: str):
    """Admin: combine 2-4 versions into one. The first ticked version (in tree order) is the base."""
    login = need_login(request)
    if not is_admin(login):
        raise HTTPException(403)
    form = await request.form()
    picked = list(dict.fromkeys(str(v) for v in form.getlist("versions")))
    if not 2 <= len(picked) <= MERGE_MAX:
        raise HTTPException(400, f"Tick 2 to {MERGE_MAX} versions to merge")
    with db.connect() as conn:
        rows = {r["id"]: r for r in conn.execute(
            f"SELECT * FROM versions WHERE game = ? AND id IN ({','.join('?' * len(picked))})", (slug, *picked))}
        if len(rows) != len(picked):
            raise HTTPException(404, "Unknown version")
        if any(r["retired_into"] for r in rows.values()):
            raise HTTPException(400, "One of these versions was already merged into a newer one")
        mid = conn.execute("INSERT INTO merges (game, versions, login, build_note, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                           (slug, json.dumps(picked), login, "Waiting for the builder", db.now(), db.now())).lastrowid
        db.emit(conn, "MergeRequested", login, game=slug, merge=mid, versions=picked)
    return RedirectResponse(f"/g/{slug}/tree#merges", status_code=303)


@app.post("/g/{slug}/merge-idea")
async def merge_idea(request: Request, slug: str):
    """Any player: suggest combining 2-4 versions. It becomes an idea in the normal list: others vote, and it is
    built like any idea (Build this, or Claude's automatic pick at enough votes)."""
    login = need_login(request)
    form = await request.form()
    picked = list(dict.fromkeys(str(v) for v in form.getlist("versions")))
    if not 2 <= len(picked) <= MERGE_MAX:
        raise HTTPException(400, f"Tick 2 to {MERGE_MAX} versions to merge")
    with db.connect() as conn:
        game = conn.execute("SELECT * FROM games WHERE slug = ?", (slug,)).fetchone()
        if not game or game["kind"] != "game":
            raise HTTPException(404, "No such game")
        rows = {r["id"]: r for r in conn.execute(
            f"SELECT * FROM versions WHERE game = ? AND id IN ({','.join('?' * len(picked))})", (slug, *picked))}
        if len(rows) != len(picked):
            raise HTTPException(404, "Unknown version")
        if any(r["retired_into"] for r in rows.values()):
            raise HTTPException(400, "One of these versions was already merged into a newer one")
        if not eligible_any(conn, login, picked):
            raise HTTPException(403, "Reach a milestone in one of these versions first")
        need_idea_ok(conn, login)
        if not is_admin(login) and suggestions_left(conn, login) <= 0:
            raise HTTPException(429, "No ideas left today for your level. Vote for others in the meantime!")
        dup = conn.execute("SELECT id FROM suggestions WHERE game = ? AND merge_versions = ? "
                           "AND status IN ('open', 'accepted', 'building')", (slug, json.dumps(picked))).fetchone()
        if dup:
            return RedirectResponse(f"/g/{slug}/v/{picked[0]}#suggestions", status_code=303)
        short = [p.removeprefix(f"{slug}-") for p in picked]
        title = f"versions {', '.join(short[:-1])} and {short[-1]} were combined into one"
        body = "Combine these versions so the new one keeps every feature:\n" + "\n".join(
            f"- {p}: {rows[p]['changelog'] or 'the first version'}" for p in picked)
        sid = conn.execute(
            "INSERT INTO suggestions (game, base_version, login, title, body, merge_versions, bonus_votes, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (slug, picked[0], login, title, body[:2000], json.dumps(picked), xp.totals(conn, login)["bonus_votes"], db.now()),
        ).lastrowid
        db.emit(conn, "SuggestionSubmitted", login, game=slug, version=picked[0], suggestion=sid, title=title, merge=picked)
    return RedirectResponse(f"/g/{slug}/v/{picked[0]}#suggestions", status_code=303)


def merge_job_for(conn, m) -> dict:
    """Mark a queued merge as building and describe it for the worker."""
    g = conn.execute("SELECT * FROM games WHERE slug = ?", (m["game"],)).fetchone()
    vs = [dict(version_row(conn, vid)) for vid in json.loads(m["versions"])]
    conn.execute("UPDATE merges SET status = 'building', build_note = 'The AI builder is merging', updated_at = ? WHERE id = ?",
                 (db.now(), m["id"]))
    db.emit(conn, "BuildStarted", "worker", game=m["game"], merge=m["id"], suggestion=m["suggestion"])
    return {"kind": "merge", "merge": m["id"], "game": g["slug"], "game_name": g["name"], "repo": g["repo"], "author": m["login"],
            "versions": [{k: v[k] for k in ("id", "sha", "changelog", "credited_login")} for v in vs],
            "progress": f"/api/worker/merges/{m['id']}/progress", "result": f"/api/worker/merges/{m['id']}/result"}


def merge_job(conn) -> dict | None:
    m = conn.execute("SELECT * FROM merges WHERE status = 'queued' ORDER BY id LIMIT 1").fetchone()
    return merge_job_for(conn, m) if m else None


def merge_for_idea(conn, s) -> dict:
    """A player's merge idea was picked for building: start a merge linked to it."""
    mid = conn.execute(
        "INSERT INTO merges (game, versions, login, suggestion, build_note, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (s["game"], s["merge_versions"], s["login"], s["id"], "Waiting for the builder", db.now(), db.now())).lastrowid
    set_status(conn, s["id"], "building", "The AI builder is merging")
    m = conn.execute("SELECT * FROM merges WHERE id = ?", (mid,)).fetchone()
    return merge_job_for(conn, m)


@app.post("/api/worker/merges/{mid}/progress")
async def merge_progress(request: Request, mid: int):
    need_worker(request)
    message = str((await request.json()).get("message", ""))[:200]
    with db.connect() as conn:
        if conn.execute("UPDATE merges SET build_note = ?, updated_at = ? WHERE id = ? AND status = 'building'",
                        (message, db.now(), mid)).rowcount == 0:
            raise HTTPException(400, "This merge is not being built")
        sid = conn.execute("SELECT suggestion FROM merges WHERE id = ?", (mid,)).fetchone()["suggestion"]
        if sid:
            set_status(conn, sid, "building", message)
            db.emit(conn, "BuildProgress", "worker", suggestion=sid, merge=mid, step="merge", message=message)
    return {"ok": True}


@app.post("/api/worker/merges/{mid}/result")
async def merge_result(request: Request, mid: int):
    need_worker(request)
    body = await request.json()
    with db.connect() as conn:
        m = conn.execute("SELECT * FROM merges WHERE id = ?", (mid,)).fetchone()
        if not m or m["status"] != "building":
            raise HTTPException(400, "This merge is not being built")
        g = conn.execute("SELECT * FROM games WHERE slug = ?", (m["game"],)).fetchone()
        if body.get("status") != "done":
            note = str(body.get("reason", ""))[:500] or "The merge failed"
            conn.execute("UPDATE merges SET status = 'failed', build_note = ?, updated_at = ? WHERE id = ?", (note, db.now(), mid))
            if m["suggestion"]:
                set_status(conn, m["suggestion"], "failed", note)
            db.emit(conn, "BuildFailed", "worker", game=m["game"], merge=mid, suggestion=m["suggestion"], reason=note)
            return {"ok": True}
    versions = json.loads(m["versions"])
    try:
        vid = install(m["game"], g["repo"], str(body.get("sha", "")), parent=versions[0],
                      changelog=str(body.get("changelog", ""))[:1000], actor="worker",
                      credited_login=m["login"] if m["suggestion"] else None, suggestion_id=m["suggestion"])
    except Exception as e:  # noqa: BLE001
        with db.connect() as conn:
            conn.execute("UPDATE merges SET status = 'failed', build_note = ?, updated_at = ? WHERE id = ?",
                         (f"Install failed: {e}"[:500], db.now(), mid))
            if m["suggestion"]:
                set_status(conn, m["suggestion"], "failed", f"Install failed: {e}"[:500])
        raise HTTPException(502, f"install failed: {e}")
    with db.connect() as conn:
        conn.execute("UPDATE versions SET merged_from = ? WHERE id = ?", (json.dumps(versions), vid))
        conn.execute("UPDATE merges SET status = 'live', result_version = ?, build_note = ?, updated_at = ? WHERE id = ?",
                     (vid, str(body.get("changelog", ""))[:500], db.now(), mid))
        db.emit(conn, "VersionsMerged", "worker", game=m["game"], merge=mid, version=vid, versions=versions)
        retire_merged(conn, m["game"], vid, versions)
        if m["suggestion"]:  # a player's merge idea: it went live like any idea
            set_status(conn, m["suggestion"], "live", str(body.get("changelog", ""))[:500], result_version=vid)
            db.emit(conn, "BuildSucceeded", "worker", game=m["game"], suggestion=m["suggestion"], version=vid, author=m["login"])
            xp.award(conn, m["login"], xp.LIVE, "live", game=m["game"], version=vid)
    return {"ok": True, "version": vid}


@app.post("/merges/{mid}/retry")
def merge_retry(request: Request, mid: int):
    if not is_admin(me(request)):
        raise HTTPException(403)
    with db.connect() as conn:
        m = conn.execute("SELECT * FROM merges WHERE id = ?", (mid,)).fetchone()
        if not m or m["status"] != "failed":
            raise HTTPException(400, "Only failed merges can be retried")
        if m["suggestion"]:  # retry the idea: it starts a fresh merge when the worker picks it up
            conn.execute("UPDATE merges SET status = 'retried', updated_at = ? WHERE id = ?", (db.now(), mid))
            set_status(conn, m["suggestion"], "accepted", "Waiting for the builder")
            return RedirectResponse(f"/g/{m['game']}/tree#merges", status_code=303)
        conn.execute("UPDATE merges SET status = 'queued', build_note = 'Waiting for the builder', updated_at = ? WHERE id = ?",
                     (db.now(), mid))
    return RedirectResponse(f"/g/{m['game']}/tree#merges", status_code=303)


# ---------- login ----------

@app.get("/login")
def login(request: Request, next: str = "/"):
    if not CLIENT_ID:
        raise HTTPException(503, "GitHub login is not configured yet")
    state = secrets.token_urlsafe(24)
    request.session["oauth_state"] = state
    request.session["next"] = next if next.startswith("/") and not next.startswith("//") else "/"
    query = urlencode({"client_id": CLIENT_ID, "redirect_uri": f"{BASE_URL}/auth/callback", "state": state})
    return RedirectResponse(f"https://github.com/login/oauth/authorize?{query}")


@app.get("/auth/callback")
def callback(request: Request, code: str = "", state: str = ""):
    expected = request.session.pop("oauth_state", None)
    if not code or not expected or not hmac.compare_digest(state, expected):
        return RedirectResponse("/")
    token = httpx.post(
        "https://github.com/login/oauth/access_token",
        data={"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "code": code},
        headers={"Accept": "application/json"}, timeout=15,
    ).json().get("access_token")
    if not token:
        return RedirectResponse("/")
    user = httpx.get("https://api.github.com/user", headers={"Authorization": f"Bearer {token}"}, timeout=15).json()
    login = user["login"]
    with db.connect() as conn:
        why = sign_in_refused(conn, login)
        if why:
            db.emit(conn, "AdminSignInRefused", login, reason=why)
            return HTMLResponse(f"<!doctype html><meta charset=utf-8><title>Evolvia</title><p>{why}</p><p><a href='/'>Back</a></p>",
                                status_code=403)
    request.session["login"] = login
    with db.connect() as conn:
        if conn.execute("INSERT OR IGNORE INTO players (login, created_at) VALUES (?, ?)", (login, db.now())).rowcount:
            db.emit(conn, "PlayerJoined", login)
    return RedirectResponse(request.session.pop("next", "/"), status_code=303)


def sign_in_refused(conn, login: str) -> str | None:
    if is_admin(login):
        return None
    r = settings.restriction(conn, login)
    if r and r["level"] == "banned":
        return "This account cannot sign in to Evolvia."
    if settings.get(conn, "sign_in") == "roster":
        allowed = {a.strip().lower() for a in settings.get(conn, "allowed_logins").split(",") if a.strip()}
        if login.lower() not in roster() and login.lower() not in allowed:
            return "Evolvia is open to the class only right now. Ask the instructor to add your GitHub login."
    return None


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


# ---------- game API (called by static/game.js when the game frame sends a message) ----------

@app.post("/api/sessions")
async def start_session(request: Request):
    login = need_login(request)
    body = await request.json()
    vid, seed = str(body.get("version", "")), body.get("seed")
    with db.connect() as conn:
        version_row(conn, vid)
        first = conn.execute("SELECT 1 FROM sessions WHERE login = ? AND version = ? LIMIT 1", (login, vid)).fetchone() is None
        sid = conn.execute(
            "INSERT INTO sessions (login, version, seed, started_at) VALUES (?, ?, ?, ?)",
            (login, vid, int(seed) if isinstance(seed, int) else None, db.now()),
        ).lastrowid
        db.emit(conn, "SessionStarted", login, version=vid, session=sid)
        if first:
            xp.award_player(conn, vid, login)
    return {"session": sid}


def own_session(conn, sid: int, login: str):
    s = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
    if not s or s["login"] != login:
        raise HTTPException(404, "No such session")
    return s


@app.post("/api/sessions/{sid}/milestone")
async def milestone(request: Request, sid: int):
    login = need_login(request)
    body = await request.json()
    mid = str(body.get("id", ""))
    with db.connect() as conn:
        s = own_session(conn, sid, login)
        v = version_row(conn, s["version"])
        m = next((x for x in json.loads(v["milestones"]) if x["id"] == mid), None)
        if not m:
            raise HTTPException(400, "Unknown milestone")
        elapsed = (datetime.now(UTC) - datetime.fromisoformat(s["started_at"])).total_seconds()
        if elapsed < m["minSeconds"]:
            db.emit(conn, "MilestoneRejected", login, version=s["version"], milestone=mid, seconds=round(elapsed, 1))
            return JSONResponse({"ok": False, "reason": "too fast"}, status_code=400)
        first_here = conn.execute("SELECT 1 FROM milestones WHERE login = ? AND version = ? LIMIT 1",
                                  (login, s["version"])).fetchone() is None
        new = conn.execute(
            "INSERT OR IGNORE INTO milestones (login, version, milestone, session, seconds, reached_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (login, s["version"], mid, sid, int(elapsed), db.now()),
        ).rowcount
        if new:
            db.emit(conn, "MilestoneReached", login, game=v["game"], version=s["version"], milestone=mid,
                    seconds=int(elapsed))
            if first_here:
                xp.award(conn, login, xp.MILESTONE, "milestone", game=v["game"], version=s["version"])
        return {"ok": True, "new": bool(new), "name": m["name"], "eligible": eligible(conn, login, s["version"])}


@app.post("/api/sessions/{sid}/end")
async def end_session(request: Request, sid: int):
    login = need_login(request)
    body = await request.json()
    with db.connect() as conn:
        s = own_session(conn, sid, login)
        if s["ended_at"]:
            return {"ok": True}
        secs = int((datetime.now(UTC) - datetime.fromisoformat(s["started_at"])).total_seconds())
        score = body.get("score") if isinstance(body.get("score"), int) else None
        conn.execute("UPDATE sessions SET ended_at = ?, score = ?, seconds = ? WHERE id = ?", (db.now(), score, secs, sid))
        db.emit(conn, "SessionEnded", login, version=s["version"], session=sid, score=score, seconds=secs)
    return {"ok": True}


# ---------- suggestions and votes ----------

@app.post("/g/{slug}/v/{vid}/suggest")
def suggest(request: Request, slug: str, vid: str, title: str = Form(...), body: str = Form("")):
    login = need_login(request)
    title, body = strip_what_if(title).strip()[:140], body.strip()[:2000]
    if len(title) < 5:
        raise HTTPException(400, "Describe your idea in at least a few words")
    with db.connect() as conn:
        v = version_row(conn, vid)
        if v["game"] != slug:
            raise HTTPException(404)
        if conn.execute("SELECT kind FROM games WHERE slug = ?", (slug,)).fetchone()["kind"] != "game":
            raise HTTPException(400, "Prototypes don't take suggestions. Vote for one in its round.")
        if not eligible(conn, login, vid):
            raise HTTPException(403, "Reach a milestone in this version first")
        need_idea_ok(conn, login, title, body)
        if not is_admin(login) and suggestions_left(conn, login) <= 0:
            raise HTTPException(429, "No ideas left today for your level. Vote for others in the meantime!")
        sid = conn.execute(
            "INSERT INTO suggestions (game, base_version, login, title, body, bonus_votes, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (slug, vid, login, title, body, xp.totals(conn, login)["bonus_votes"], db.now()),
        ).lastrowid
        db.emit(conn, "SuggestionSubmitted", login, game=slug, version=vid, suggestion=sid, title=title)
    return RedirectResponse(f"/g/{slug}/v/{vid}#suggestions", status_code=303)


@app.post("/suggestions/{sid}/vote")
def vote(request: Request, sid: int):
    login = need_login(request)
    with db.connect() as conn:
        s = conn.execute("SELECT * FROM suggestions WHERE id = ?", (sid,)).fetchone()
        if not s or s["status"] != "open":
            raise HTTPException(404, "No such open suggestion")
        if s["login"] == login:
            raise HTTPException(400, "You can't vote for your own idea")
        need_vote_ok(conn, login)
        if not (eligible_any(conn, login, merge_list(s)) if s["merge_versions"] else eligible(conn, login, s["base_version"])):
            raise HTTPException(403, "Reach a milestone in this version first")
        weight = xp.totals(conn, login)["vote_weight"]
        if conn.execute("INSERT OR IGNORE INTO votes (suggestion, login, weight, created_at) VALUES (?, ?, ?, ?)",
                        (sid, login, weight, db.now())).rowcount:
            db.emit(conn, "SuggestionVoted", login, game=s["game"], suggestion=sid, weight=weight)
            xp.award(conn, s["login"], xp.VOTE, "vote", game=s["game"], version=s["base_version"])
    return RedirectResponse(f"/g/{s['game']}/v/{s['base_version']}#suggestions", status_code=303)


# ---------- building ideas: admin decides, the worker builds ----------

def set_status(conn, sid: int, status: str, note: str = "", result_version: str | None = None):
    conn.execute("UPDATE suggestions SET status = ?, build_note = ?, result_version = COALESCE(?, result_version), updated_at = ? "
                 "WHERE id = ?", (status, note, result_version, db.now(), sid))


@app.post("/suggestions/{sid}/accept")
def accept(request: Request, sid: int):
    login = need_login(request)
    if not is_admin(login):
        raise HTTPException(403)
    with db.connect() as conn:
        s = conn.execute("SELECT * FROM suggestions WHERE id = ?", (sid,)).fetchone()
        if not s:
            raise HTTPException(404)
        if s["status"] in ("accepted", "building", "live"):  # already on its way (a second click or an old page)
            return RedirectResponse(f"/g/{s['game']}/v/{s['base_version']}#builds", status_code=303)
        if s["status"] not in ("open", "failed"):
            raise HTTPException(400, "Only open or failed ideas can be sent to the builder")
        set_status(conn, sid, "accepted", "Waiting for the builder")
        db.emit(conn, "SuggestionAccepted", login, game=s["game"], suggestion=sid, title=s["title"], author=s["login"])
    return RedirectResponse(f"/g/{s['game']}/v/{s['base_version']}#suggestions", status_code=303)


@app.post("/suggestions/{sid}/reject")
def reject(request: Request, sid: int, reason: str = Form("")):
    login = need_login(request)
    if not is_admin(login):
        raise HTTPException(403)
    with db.connect() as conn:
        s = conn.execute("SELECT * FROM suggestions WHERE id = ?", (sid,)).fetchone()
        if not s:
            raise HTTPException(404)
        set_status(conn, sid, "rejected", reason.strip()[:300] or "Rejected by the course instructor")
        db.emit(conn, "SuggestionRejected", login, game=s["game"], suggestion=sid, reason=reason.strip()[:300])
    return RedirectResponse(f"/g/{s['game']}/v/{s['base_version']}#suggestions", status_code=303)


def need_worker(request: Request):
    auth = request.headers.get("authorization", "")
    if not WORKER_TOKEN or not hmac.compare_digest(auth, f"Bearer {WORKER_TOKEN}"):
        raise HTTPException(401)


@app.post("/g/{slug}/v/{vid}/promote")
def promote(request: Request, slug: str, vid: str):
    login = need_login(request)
    if not is_admin(login):
        raise HTTPException(403)
    with db.connect() as conn:
        v = version_row(conn, vid)
        if v["game"] != slug:
            raise HTTPException(404)
        conn.execute("UPDATE games SET main_version = ? WHERE slug = ?", (vid, slug))
        db.emit(conn, "VersionPromoted", login, game=slug, version=vid)
    return RedirectResponse(f"/g/{slug}/v/{vid}", status_code=303)


def builds_today(conn) -> int:
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
    return conn.execute("SELECT COUNT(*) FROM events WHERE type = 'BuildStarted' AND at >= ?", (since,)).fetchone()[0]


def builder_held(conn) -> str | None:
    """Why the worker gets no job now (the /admin kill switch or the daily build limit), or None."""
    if settings.get(conn, "builds_paused"):
        return "paused by the instructor"
    cap = settings.get(conn, "builds_per_day")
    if cap and builds_today(conn) >= cap:
        return f"daily limit of {cap} AI builds reached"
    return None


def auto_pick(conn):
    """The top-voted open idea that has enough votes, in a game that has not used today's automatic builds.

    The author's level bonus helps an idea win, but never alone: at least one other player must have voted.
    """
    min_votes, per_game = settings.get(conn, "auto_build_min_votes"), settings.get(conn, "auto_builds_per_day")
    if min_votes <= 0:
        return None
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
    s = conn.execute(
        f"SELECT s.*, {VOTES} AS votes FROM suggestions s "
        f"WHERE s.status = 'open' AND {VOTES} >= ? "
        "AND EXISTS (SELECT 1 FROM votes v WHERE v.suggestion = s.id AND v.login <> s.login) "
        "AND (SELECT COUNT(*) FROM events e WHERE e.type = 'SuggestionAccepted' AND e.actor = 'claude' AND e.at >= ? "
        "     AND json_extract(e.data, '$.game') = s.game) < ? "
        "ORDER BY votes DESC, s.id LIMIT 1",
        (min_votes, since, per_game),
    ).fetchone()
    if s:
        db.emit(conn, "SuggestionAccepted", "claude", game=s["game"], suggestion=s["id"], title=s["title"], author=s["login"],
                votes=s["votes"], rule=f"top-voted with at least {min_votes} votes, one or more from another player")
    return s


@app.post("/api/worker/next")
def worker_next(request: Request):
    """Hand the oldest accepted idea to the build worker and mark it as building."""
    need_worker(request)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rounds.advance(conn)
        held = builder_held(conn)
        if held:
            return {"job": None, "held": held}
        job = round_job(conn)
        if job:
            return {"job": job}
        s = conn.execute("SELECT * FROM suggestions WHERE status = 'accepted' ORDER BY updated_at, id LIMIT 1").fetchone()
        if not s:
            job = merge_job(conn)
            if job:
                return {"job": job}
            s = auto_pick(conn)
        if not s:
            return {"job": None}
        if s["merge_versions"]:
            return {"job": merge_for_idea(conn, s)}
        g = conn.execute("SELECT * FROM games WHERE slug = ?", (s["game"],)).fetchone()
        v = version_row(conn, s["base_version"])
        set_status(conn, s["id"], "building", "The AI builder is working on it")
        db.emit(conn, "BuildStarted", "worker", game=s["game"], suggestion=s["id"], base_version=v["id"])
    return {"job": {"kind": "suggestion", "progress": f"/api/worker/{s['id']}/progress", "result": f"/api/worker/{s['id']}/result",
                    "suggestion": s["id"], "game": g["slug"], "game_name": g["name"], "repo": g["repo"],
                    "base_version": v["id"], "base_sha": v["sha"], "title": s["title"], "body": s["body"], "author": s["login"]}}


@app.post("/api/worker/{sid}/progress")
async def worker_progress(request: Request, sid: int):
    """A build step, shown live on the idea's card: {"step": "build", "message": "Writing the code (try 1 of 3)…"}."""
    need_worker(request)
    body = await request.json()
    step, message = str(body.get("step", ""))[:40], str(body.get("message", ""))[:200]
    with db.connect() as conn:
        s = conn.execute("SELECT * FROM suggestions WHERE id = ?", (sid,)).fetchone()
        if not s or s["status"] != "building":
            raise HTTPException(400, "This idea is not being built")
        set_status(conn, sid, "building", message)
        db.emit(conn, "BuildProgress", "worker", game=s["game"], suggestion=sid, step=step, message=message)
    return {"ok": True}


@app.get("/api/games")
def games_list():
    """Games and prototypes: slug, name, kind, main version. For event consumers (names are not in the events)."""
    with db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT slug, name, kind, main_version FROM games ORDER BY created_at")]


@app.get("/api/games/{slug}/builds")
def builds_status(slug: str):
    """Ideas that left the open list: status, live note and the new version. Polled by the game page."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, status, build_note, result_version, COALESCE(updated_at, created_at) AS updated_at FROM suggestions "
            "WHERE game = ? AND status != 'open' ORDER BY COALESCE(updated_at, created_at) DESC LIMIT 20", (slug,)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/worker/{sid}/result")
async def worker_result(request: Request, sid: int):
    """status: done (sha + changelog) | rejected (reason shown to the player) | failed (reason)."""
    need_worker(request)
    body = await request.json()
    status, note = body.get("status"), str(body.get("reason", ""))[:500]
    with db.connect() as conn:
        s = conn.execute("SELECT * FROM suggestions WHERE id = ?", (sid,)).fetchone()
        if not s or s["status"] != "building":
            raise HTTPException(400, "This idea is not being built")
        g = conn.execute("SELECT * FROM games WHERE slug = ?", (s["game"],)).fetchone()
        if status == "rejected":
            set_status(conn, sid, "rejected", note)
            db.emit(conn, "SuggestionRejected", "worker", game=s["game"], suggestion=sid, reason=note)
            return {"ok": True}
        if status == "failed":
            set_status(conn, sid, "failed", note)
            db.emit(conn, "BuildFailed", "worker", game=s["game"], suggestion=sid, reason=note)
            return {"ok": True}
        if status != "done":
            raise HTTPException(400, "status must be done, rejected or failed")
    sha, changelog = str(body.get("sha", "")), str(body.get("changelog", ""))[:1000]
    try:
        vid = install(s["game"], g["repo"], sha, parent=s["base_version"], changelog=changelog,
                      credited_login=s["login"], suggestion_id=sid, actor="worker")
    except Exception as e:  # noqa: BLE001 — report any install problem back to the worker
        with db.connect() as conn:
            set_status(conn, sid, "failed", f"Install failed: {e}"[:500])
            db.emit(conn, "BuildFailed", "worker", game=s["game"], suggestion=sid, reason=str(e)[:300])
        raise HTTPException(502, f"install failed: {e}")
    with db.connect() as conn:
        set_status(conn, sid, "live", changelog, result_version=vid)
        db.emit(conn, "BuildSucceeded", "worker", game=s["game"], suggestion=sid, version=vid, author=s["login"])
        xp.award(conn, s["login"], xp.LIVE, "live", game=s["game"], version=vid)
    return {"ok": True, "version": vid}


# ---------- idea rounds and prototype rounds (DESIGN.md §4.1-4.2) ----------

def round_row(conn, rid: int):
    r = conn.execute("SELECT * FROM rounds WHERE id = ?", (rid,)).fetchone()
    if not r:
        raise HTTPException(404, "No such round")
    return r


@app.get("/rounds")
def rounds_index(request: Request):
    with db.connect() as conn:
        rounds.advance(conn)
        r = rounds.active(conn)
        if r:
            return RedirectResponse(f"/rounds/{r['id']}", status_code=302)
        last = conn.execute("SELECT id FROM rounds WHERE kind = 'round' ORDER BY id DESC LIMIT 1").fetchone()
    if last:
        return RedirectResponse(f"/rounds/{last['id']}", status_code=302)
    return page(request, "round.html", r=None, past=[], board=[], protos=[], can_open=can_open_round(request),
                my_idea=None, my_vote=None, winner_game=None)


def can_open_round(request: Request) -> bool:
    with db.connect() as conn:
        return rounds.can_open(conn, me(request), is_admin(me(request))) and not rounds.active(conn)


@app.get("/rounds/{rid}", response_class=HTMLResponse)
def round_page(request: Request, rid: int):
    login = me(request)
    with db.connect() as conn:
        rounds.advance(conn)
        r = round_row(conn, rid)
        past = conn.execute("SELECT * FROM rounds WHERE kind = 'round' ORDER BY id DESC LIMIT 20").fetchall()
        my_idea = conn.execute("SELECT * FROM ideas WHERE round = ? AND login = ?", (rid, login)).fetchone() if login else None
        my_vote = conn.execute("SELECT idea FROM proto_votes WHERE round = ? AND login = ?", (rid, login)).fetchone() if login else None
        board = rounds.board(conn, login)
        protos = rounds.prototypes(conn, rid, login)
        winner_game = conn.execute("SELECT * FROM games WHERE slug = ? AND kind = 'game'", (r["game"],)).fetchone() if r["game"] else None
        can_open = rounds.can_open(conn, login, is_admin(login)) and not rounds.active(conn)
    return page(request, "round.html", r=r, past=past, board=board, protos=protos, my_idea=my_idea,
                my_vote=my_vote["idea"] if my_vote else None, winner_game=winner_game, can_open=can_open)


@app.post("/rounds")
def round_open(request: Request, title: str = Form(...), idea_hours: float = Form(72), vote_hours: float = Form(48)):
    login = need_login(request)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not rounds.can_open(conn, login, is_admin(login)):
            raise HTTPException(403, "Only the instructor and Architects can open a round")
        if rounds.active(conn):
            raise HTTPException(400, "A round is already running")
        title = title.strip()[:100] or "Idea round"
        rid = rounds.open_round(conn, login, title, min(max(idea_hours, 0.05), 24 * 14), min(max(vote_hours, 0.05), 24 * 14))
    return RedirectResponse(f"/rounds/{rid}", status_code=303)


@app.post("/rounds/{rid}/ideas")
def idea_post(request: Request, rid: int, title: str = Form(...), body: str = Form("")):
    login = need_login(request)
    title, body = title.strip()[:140], body.strip()[:1000]
    if len(title) < 5:
        raise HTTPException(400, "Describe your game in at least a few words")
    with db.connect() as conn:
        rounds.advance(conn)
        if round_row(conn, rid)["status"] != "ideas":
            raise HTTPException(400, "This round no longer takes ideas")
        if conn.execute("SELECT 1 FROM ideas WHERE round = ? AND login = ?", (rid, login)).fetchone():
            raise HTTPException(429, "One idea per player per round")
        need_idea_ok(conn, login, title, body)
        iid = conn.execute("INSERT INTO ideas (round, login, title, body, created_at) VALUES (?, ?, ?, ?, ?)",
                           (rid, login, title, body, db.now())).lastrowid
        db.emit(conn, "IdeaSubmitted", login, round=rid, idea=iid, text=title)
    return RedirectResponse(f"/rounds/{rid}#board", status_code=303)


@app.post("/ideas/{iid}/vote")
def idea_vote(request: Request, iid: int):
    login = need_login(request)
    with db.connect() as conn:
        rounds.advance(conn)
        i = conn.execute("SELECT * FROM ideas WHERE id = ?", (iid,)).fetchone()
        r = rounds.active(conn)
        if not i or i["status"] != "open" or not r or r["status"] != "ideas":
            raise HTTPException(400, "Ideas can be voted on while a round takes ideas")
        if i["login"] == login:
            raise HTTPException(400, "You can't vote for your own idea")
        need_vote_ok(conn, login)
        weight = xp.totals(conn, login)["vote_weight"]
        if conn.execute("INSERT OR IGNORE INTO idea_votes (idea, login, weight, created_at) VALUES (?, ?, ?, ?)",
                        (iid, login, weight, db.now())).rowcount:
            db.emit(conn, "IdeaVoted", login, round=r["id"], idea=iid, weight=weight)
            xp.award(conn, i["login"], xp.VOTE, "vote")
    return RedirectResponse(f"/rounds/{r['id']}#board", status_code=303)


@app.post("/rounds/{rid}/vote")
def prototype_vote(request: Request, rid: int, idea: int = Form(...)):
    login = need_login(request)
    with db.connect() as conn:
        rounds.advance(conn)
        if round_row(conn, rid)["status"] != "voting":
            raise HTTPException(400, "This round is not voting")
        p = next((x for x in rounds.prototypes(conn, rid, login) if x["id"] == idea and x["status"] == "built"), None)
        if not p:
            raise HTTPException(404, "No such prototype in this round")
        if not p["reached"]:
            raise HTTPException(403, "Reach a milestone in this prototype first")
        need_vote_ok(conn, login)
        if conn.execute("INSERT OR IGNORE INTO proto_votes (round, login, idea, created_at) VALUES (?, ?, ?, ?)",
                        (rid, login, idea, db.now())).rowcount:
            db.emit(conn, "PrototypeVoted", login, round=rid, idea=idea)
    return RedirectResponse(f"/rounds/{rid}#prototypes", status_code=303)


@app.post("/rounds/{rid}/next")
def round_next(request: Request, rid: int):
    """Admin: end the current phase now (ideas or voting)."""
    if not is_admin(me(request)):
        raise HTTPException(403)
    with db.connect() as conn:
        rounds.force_next(conn, round_row(conn, rid))
        rounds.advance(conn)
    return RedirectResponse(f"/rounds/{rid}", status_code=303)


@app.post("/ideas/{iid}/retry")
def idea_retry(request: Request, iid: int):
    """Admin: build a failed prototype again while its round is still prototyping."""
    if not is_admin(me(request)):
        raise HTTPException(403)
    with db.connect() as conn:
        i = conn.execute("SELECT * FROM ideas WHERE id = ?", (iid,)).fetchone()
        if not i or i["status"] != "failed" or round_row(conn, i["proto_round"])["status"] not in ("prototyping", "voting"):
            raise HTTPException(400, "Only failed prototypes of a running round can be retried")
        conn.execute("UPDATE ideas SET status = 'queued', build_note = 'Waiting for the builder', updated_at = ? WHERE id = ?",
                     (db.now(), iid))
        conn.execute("UPDATE rounds SET status = 'prototyping' WHERE id = ? AND status = 'voting'", (i["proto_round"],))
    return RedirectResponse(f"/rounds/{i['proto_round']}#prototypes", status_code=303)


def game_description(title: str) -> str:
    """A player-made game's card text: its idea, "A game where …"."""
    title = " ".join(str(title or "").split()).rstrip(".")
    return f"A game where {title}."[:300] if title else ""


def round_job(conn) -> dict | None:
    """Worker jobs from rounds: create the winner's repo first, then build queued prototypes."""
    r = conn.execute("SELECT * FROM rounds WHERE status = 'creating' ORDER BY id LIMIT 1").fetchone()
    if r:
        w = conn.execute("SELECT i.*, g.main_version FROM ideas i JOIN games g ON g.slug = i.proto_game WHERE i.id = ?",
                         (r["winner"],)).fetchone()
        v = version_row(conn, w["main_version"])
        conn.execute("UPDATE rounds SET status = 'publishing', note = 'The worker is creating the game repository' "
                     "WHERE id = ?", (r["id"],))
        return {"kind": "create_game", "round": r["id"], "slug": r["game"], "name": w["game_name"] or w["title"],
                "description": f"Evolvia game: {w['title']} (idea by @{w['login']})", "author": w["login"],
                "owner": rounds.GAMES_OWNER, "source_repo": rounds.PROTOTYPES_REPO, "sha": v["sha"],
                "result": f"/api/worker/rounds/{r['id']}/game"}
    i = conn.execute("SELECT * FROM ideas WHERE status = 'queued' ORDER BY updated_at, id LIMIT 1").fetchone()
    if not i:
        return None
    conn.execute("UPDATE ideas SET status = 'building', build_note = 'The AI builder is working on it', updated_at = ? "
                 "WHERE id = ?", (db.now(), i["id"]))
    db.emit(conn, "BuildStarted", "worker", round=i["proto_round"], idea=i["id"], prototype=True)
    return {"kind": "prototype", "idea": i["id"], "round": i["proto_round"], "repo": rounds.PROTOTYPES_REPO,
            "base_ref": "main", "title": i["title"], "body": i["body"], "author": i["login"],
            "progress": f"/api/worker/ideas/{i['id']}/progress", "result": f"/api/worker/ideas/{i['id']}/result"}


@app.post("/api/worker/ideas/{iid}/progress")
async def prototype_progress(request: Request, iid: int):
    need_worker(request)
    body = await request.json()
    message = str(body.get("message", ""))[:200]
    with db.connect() as conn:
        if conn.execute("UPDATE ideas SET build_note = ?, updated_at = ? WHERE id = ? AND status = 'building'",
                        (message, db.now(), iid)).rowcount == 0:
            raise HTTPException(400, "This prototype is not being built")
    return {"ok": True}


@app.post("/api/worker/ideas/{iid}/result")
async def prototype_result(request: Request, iid: int):
    """status: done (sha, changelog, name) | rejected | failed (reason)."""
    need_worker(request)
    body = await request.json()
    status, note = body.get("status"), str(body.get("reason", ""))[:500]
    with db.connect() as conn:
        i = conn.execute("SELECT * FROM ideas WHERE id = ?", (iid,)).fetchone()
        if not i or i["status"] != "building":
            raise HTTPException(400, "This prototype is not being built")
        if status in ("rejected", "failed"):
            conn.execute("UPDATE ideas SET status = ?, build_note = ?, updated_at = ? WHERE id = ?", (status, note, db.now(), iid))
            db.emit(conn, "BuildFailed", "worker", round=i["proto_round"], idea=iid, reason=note, rejected=status == "rejected")
            rounds.advance(conn)
            return {"ok": True}
        if status != "done":
            raise HTTPException(400, "status must be done, rejected or failed")
        name = (str(body.get("name", "")).strip() or i["title"])[:60]
        slug = f"proto-{iid}"
        conn.execute("INSERT OR REPLACE INTO games (slug, name, repo, kind, round, created_at) VALUES (?, ?, ?, 'prototype', ?, ?)",
                     (slug, name, rounds.PROTOTYPES_REPO, i["proto_round"], db.now()))
    try:
        vid = install(slug, rounds.PROTOTYPES_REPO, str(body.get("sha", "")), changelog=str(body.get("changelog", ""))[:1000],
                      credited_login=i["login"], actor="worker")
    except Exception as e:  # noqa: BLE001
        with db.connect() as conn:
            conn.execute("UPDATE ideas SET status = 'failed', build_note = ?, updated_at = ? WHERE id = ?",
                         (f"Install failed: {e}"[:500], db.now(), iid))
            rounds.advance(conn)
        raise HTTPException(502, f"install failed: {e}")
    with db.connect() as conn:
        conn.execute("UPDATE games SET main_version = ? WHERE slug = ?", (vid, slug))
        conn.execute("UPDATE ideas SET status = 'built', proto_game = ?, game_name = ?, build_note = ?, updated_at = ? WHERE id = ?",
                     (slug, name, str(body.get("changelog", ""))[:500], db.now(), iid))
        db.emit(conn, "PrototypeBuilt", "worker", round=i["proto_round"], idea=iid, version=vid, url=f"/g/{slug}/v/{vid}")
        rounds.advance(conn)
    return {"ok": True, "version": vid}


@app.post("/api/worker/rounds/{rid}/game")
async def round_game_result(request: Request, rid: int):
    """The worker created the winner's repo: {"status": "done", "repo", "sha"} or {"status": "failed", "reason"}."""
    need_worker(request)
    body = await request.json()
    with db.connect() as conn:
        r = round_row(conn, rid)
        if r["status"] != "publishing":
            raise HTTPException(400, "This round is not creating a game")
        w = conn.execute("SELECT * FROM ideas WHERE id = ?", (r["winner"],)).fetchone()
        if body.get("status") != "done":
            conn.execute("UPDATE rounds SET status = 'creating', note = ? WHERE id = ?",
                         (f"Creating the repository failed, will retry: {body.get('reason', '')}"[:300], rid))
            return {"ok": True}
        repo = str(body.get("repo", ""))
        conn.execute("INSERT OR IGNORE INTO games (slug, name, repo, kind, round, description, created_at) "
                     "VALUES (?, ?, ?, 'game', ?, ?, ?)",
                     (r["game"], w["game_name"] or w["title"], repo, rid, game_description(w["title"]), db.now()))
    try:
        vid = install(r["game"], repo, str(body.get("sha", "")), changelog="Version 0: the winning prototype",
                      credited_login=w["login"], actor="worker")
    except Exception as e:  # noqa: BLE001
        with db.connect() as conn:
            conn.execute("UPDATE rounds SET status = 'creating', note = ? WHERE id = ?", (f"Install failed: {e}"[:300], rid))
        raise HTTPException(502, f"install failed: {e}")
    with db.connect() as conn:
        conn.execute("UPDATE games SET main_version = ? WHERE slug = ?", (vid, r["game"]))
        conn.execute("UPDATE rounds SET status = 'closed', note = '' WHERE id = ?", (rid,))
        db.emit(conn, "GameCreated", "worker", game=r["game"], repo=repo, version=vid, round=rid, idea=w["id"], author=w["login"],
                pitch=r["kind"] == "pitch")
    return {"ok": True, "version": vid}


# ---------- XP: profiles and the admin export ----------

@app.get("/p/{login}", response_class=HTMLResponse)
def profile(request: Request, login: str):
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM players WHERE login = ?", (login,)).fetchone():
            raise HTTPException(404, "No such player")
        t = xp.totals(conn, login)
        history = conn.execute("SELECT * FROM xp WHERE login = ? ORDER BY id DESC LIMIT 200", (login,)).fetchall()
        live = conn.execute("SELECT id, game, title, result_version FROM suggestions WHERE login = ? AND status = 'live' "
                            "ORDER BY id DESC", (login,)).fetchall()
    return page(request, "profile.html", player=login, t=t, history=history, live=live, levels=xp.LEVELS,
                unlocks=xp.UNLOCKS)


def roster() -> dict[str, str]:
    """GitHub login → student name, from DATA_DIR/roster.json (built from the EDP roster, as in student-portal)."""
    try:
        return {k.lower(): v for k, v in json.loads((db.DATA_DIR / "roster.json").read_text()).items()}
    except (OSError, ValueError):
        return {}


@app.get("/admin/xp.csv")
def xp_csv(request: Request):
    if not is_admin(me(request)):
        raise HTTPException(403)
    names = roster()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["login", "name", "level", "current_xp", "lifetime_xp", "live_suggestions", "confirmed_bugs"])
    with db.connect() as conn:
        for (login,) in conn.execute("SELECT login FROM players ORDER BY login").fetchall():
            t = xp.totals(conn, login)
            live = conn.execute("SELECT COUNT(*) FROM suggestions WHERE login = ? AND status = 'live'", (login,)).fetchone()[0]
            bugs = conn.execute("SELECT COUNT(*) FROM xp WHERE login = ? AND reason = 'bug'", (login,)).fetchone()[0]
            w.writerow([login, names.get(login.lower(), ""), t["level"], t["current"], t["lifetime"], live, bugs])
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="evolvia-xp.csv"'})


retire_existing_merges()


# ---------- public event feed (for students' consumers) ----------

@app.get("/api/events")
def events(after: int = 0, limit: int = 200):
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM events WHERE id > ? AND type NOT LIKE 'Admin%' ORDER BY id LIMIT ?",
                            (after, min(limit, 1000))).fetchall()
    return [{"id": r["id"], "type": r["type"], "at": r["at"], "actor": r["actor"], "data": json.loads(r["data"])} for r in rows]


# ---------- admin dashboard: activity, guardrails, player restrictions ----------

LOCAL_TZ = os.environ.get("ADMIN_TZ", "Europe/Warsaw")


def when(iso: str | None) -> str:
    """'01 Dec 09:23' in the instructor's time zone."""
    if not iso:
        return ""
    from zoneinfo import ZoneInfo
    try:
        return datetime.fromisoformat(iso).astimezone(ZoneInfo(LOCAL_TZ)).strftime("%d %b %H:%M")
    except ValueError:
        return iso


def ago(iso: str | None) -> str:
    if not iso:
        return "never"
    secs = (datetime.now(UTC) - datetime.fromisoformat(iso)).total_seconds()
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if secs >= size:
            return f"{int(secs // size)} {unit} ago"
    return "just now"


templates.env.filters["when"] = when
templates.env.filters["ago"] = ago


def need_admin(request: Request) -> str:
    login = need_login(request)
    if not is_admin(login):
        raise HTTPException(403, "Admins only")
    return login


def since(**delta) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat(timespec="seconds")


def event_summary(e) -> str:
    """One line for the admin feed: the event's data without ids nobody reads."""
    d = json.loads(e["data"]) if isinstance(e["data"], str) else e["data"]
    skip = {"session", "base_version"}
    parts = [f"{k}={v}" for k, v in d.items() if k not in skip and v not in (None, "", [])]
    return ", ".join(parts)[:220]


def admin_players(conn) -> list[dict]:
    names = roster()
    rows = conn.execute(
        "SELECT p.login, p.created_at, "
        "(SELECT COUNT(*) FROM sessions s WHERE s.login = p.login) AS sessions, "
        "(SELECT COUNT(*) FROM sessions s WHERE s.login = p.login AND s.started_at >= ?) AS sessions_7d, "
        "(SELECT COALESCE(SUM(seconds), 0) FROM sessions s WHERE s.login = p.login) AS play_seconds, "
        "(SELECT MAX(started_at) FROM sessions s WHERE s.login = p.login) AS last_play, "
        "(SELECT MAX(at) FROM events e WHERE e.actor = p.login) AS last_seen, "
        "(SELECT COUNT(*) FROM milestones m WHERE m.login = p.login) AS milestones, "
        "(SELECT COUNT(*) FROM suggestions x WHERE x.login = p.login) AS ideas, "
        "(SELECT COUNT(*) FROM suggestions x WHERE x.login = p.login AND x.status = 'live') AS live, "
        "(SELECT COUNT(*) FROM votes v WHERE v.login = p.login) AS votes, "
        "(SELECT COUNT(*) FROM events e WHERE e.actor = p.login AND e.type = 'MilestoneRejected') AS too_fast "
        "FROM players p", (since(days=7),)).fetchall()
    out = []
    for r in rows:
        t = xp.totals(conn, r["login"])
        x = settings.restriction(conn, r["login"])
        out.append({**dict(r), "name": names.get(r["login"].lower(), ""), "xp": t["current"], "lifetime": t["lifetime"],
                    "level": t["level"], "restriction": dict(x) if x else None, "admin": is_admin(r["login"])})
    out.sort(key=lambda p: p["last_seen"] or "", reverse=True)
    return out


def admin_daily(conn, days: int = 14) -> list[dict]:
    start = (datetime.now(UTC) - timedelta(days=days - 1)).date()
    out = {(start + timedelta(days=i)).isoformat(): {"active": 0, "sessions": 0, "ideas": 0, "builds": 0} for i in range(days)}
    for day, active, n in conn.execute(
            "SELECT substr(started_at, 1, 10) d, COUNT(DISTINCT login), COUNT(*) FROM sessions WHERE started_at >= ? GROUP BY d",
            (start.isoformat(),)):
        if day in out:
            out[day].update(active=active, sessions=n)
    for day, n in conn.execute("SELECT substr(created_at, 1, 10) d, COUNT(*) FROM suggestions WHERE created_at >= ? GROUP BY d",
                               (start.isoformat(),)):
        if day in out:
            out[day]["ideas"] = n
    for day, n in conn.execute("SELECT substr(at, 1, 10) d, COUNT(*) FROM events WHERE type = 'BuildStarted' AND at >= ? GROUP BY d",
                               (start.isoformat(),)):
        if day in out:
            out[day]["builds"] = n
    return [{"day": datetime.fromisoformat(d).strftime("%a %d"), **v} for d, v in out.items()]


ADMIN_EVENT_TYPES = ("PlayerJoined", "SessionStarted", "MilestoneReached", "MilestoneRejected", "SuggestionSubmitted",
                     "SuggestionVoted", "SuggestionAccepted", "SuggestionRejected", "BuildStarted", "BuildSucceeded",
                     "BuildFailed", "GameProposed", "GameCreated", "XpAwarded", "LevelReached", "AdminSettingChanged",
                     "AdminPlayerRestricted", "AdminPlayerRestrictionLifted", "AdminIdeaBlocked", "AdminSignInRefused")


@app.get("/admin", response_class=HTMLResponse)
def admin_home(request: Request, type: str = "", who: str = "", everything: int = 0):
    need_admin(request)
    with db.connect() as conn:
        d1, d7 = since(days=1), since(days=7)
        one = lambda q, *a: conn.execute(q, a).fetchone()[0]  # noqa: E731
        tiles = {
            "players": one("SELECT COUNT(*) FROM players"),
            "new_7d": one("SELECT COUNT(*) FROM players WHERE created_at >= ?", d7),
            "active_1d": one("SELECT COUNT(DISTINCT login) FROM sessions WHERE started_at >= ?", d1),
            "active_7d": one("SELECT COUNT(DISTINCT login) FROM sessions WHERE started_at >= ?", d7),
            "sessions_1d": one("SELECT COUNT(*) FROM sessions WHERE started_at >= ?", d1),
            "minutes_1d": one("SELECT COALESCE(SUM(seconds), 0) FROM sessions WHERE started_at >= ?", d1) // 60,
            "milestones_1d": one("SELECT COUNT(*) FROM milestones WHERE reached_at >= ?", d1),
            "ideas_1d": one("SELECT COUNT(*) FROM suggestions WHERE created_at >= ?", d1)
                        + one("SELECT COUNT(*) FROM ideas WHERE created_at >= ?", d1),
            "votes_1d": one("SELECT COUNT(*) FROM votes WHERE created_at >= ?", d1),
            "builds_1d": builds_today(conn),
            "live_7d": one("SELECT COUNT(*) FROM events WHERE type = 'BuildSucceeded' AND at >= ?", d7),
            "failed_7d": one("SELECT COUNT(*) FROM events WHERE type = 'BuildFailed' AND at >= ?", d7),
            "blocked_7d": one("SELECT COUNT(*) FROM events WHERE type IN ('AdminIdeaBlocked', 'AdminSignInRefused') AND at >= ?", d7),
            "too_fast_7d": one("SELECT COUNT(*) FROM events WHERE type = 'MilestoneRejected' AND at >= ?", d7),
        }
        worker_seen = one("SELECT MAX(at) FROM events WHERE actor IN ('worker', 'claude')")
        queue = {
            "suggestions": conn.execute("SELECT id, game, base_version, login, title, status, build_note, "
                                        "COALESCE(updated_at, created_at) AS at FROM suggestions "
                                        "WHERE status IN ('accepted', 'building') ORDER BY at").fetchall(),
            "ideas": conn.execute("SELECT id, login, title, status, build_note, proto_round, COALESCE(updated_at, created_at) AS at "
                                  "FROM ideas WHERE status IN ('queued', 'building') ORDER BY at").fetchall(),
            "merges": conn.execute("SELECT id, game, login, status, build_note, COALESCE(updated_at, created_at) AS at "
                                   "FROM merges WHERE status IN ('queued', 'building') ORDER BY at").fetchall(),
        }
        failures = [{**dict(e), "summary": event_summary(e)} for e in conn.execute(
            "SELECT * FROM events WHERE type = 'BuildFailed' ORDER BY id DESC LIMIT 5")]
        where, args = ["1"] if everything or type else ["type NOT IN ('BuildProgress', 'XpAwarded', 'SessionEnded')"], []
        if type:
            where, args = where + ["type = ?"], args + [type]
        if who:
            where += ["(actor = ? COLLATE NOCASE OR json_extract(data, '$.player') = ? OR json_extract(data, '$.author') = ?)"]
            args += [who, who, who]
        feed = [{**dict(e), "summary": event_summary(e)} for e in conn.execute(
            f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?", (*args, 300 if type or who else 60))]
        ctx = dict(tiles=tiles, daily=admin_daily(conn), players=admin_players(conn), queue=queue, failures=failures,
                   feed=feed, settings=settings.all_(conn), held=builder_held(conn), worker_seen=worker_seen,
                   event_types=ADMIN_EVENT_TYPES, f_type=type, f_who=who, everything=everything,
                   cap=settings.get(conn, "builds_per_day"))
    peak = max([1] + [max(d["sessions"], d["ideas"], d["builds"]) for d in ctx["daily"]])
    return page(request, "admin.html", peak=peak, **ctx)


@app.post("/admin/settings")
async def admin_settings(request: Request):
    login = need_admin(request)
    form = await request.form()
    with db.connect() as conn:
        for key, spec in settings.SPEC.items():
            try:
                if spec[0] is bool:
                    settings.set_(conn, key, key in form, login)
                elif key in form:
                    settings.set_(conn, key, str(form[key]).strip(), login)
            except ValueError as e:
                raise HTTPException(400, f"{settings.SPEC[key][2]}: {e}") from e
    return RedirectResponse("/admin#guardrails", status_code=303)


@app.post("/admin/players/{login}/restrict")
def admin_restrict(request: Request, login: str, level: str = Form(...), reason: str = Form(""), days: int = Form(0),
                   back: str = Form("")):
    admin = need_admin(request)
    if is_admin(login):
        raise HTTPException(400, "Admins cannot be restricted")
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM players WHERE login = ?", (login,)).fetchone():
            raise HTTPException(404, "No such player")
        try:
            settings.restrict(conn, login, level, reason, admin, max(0, days))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
    return RedirectResponse(back if back.startswith("/admin") else "/admin#players", status_code=303)


@app.post("/admin/players/{login}/lift")
def admin_lift(request: Request, login: str, back: str = Form("")):
    admin = need_admin(request)
    with db.connect() as conn:
        settings.lift(conn, login, admin)
    return RedirectResponse(back if back.startswith("/admin") else "/admin#players", status_code=303)


@app.post("/admin/players/{login}/xp")
def admin_xp(request: Request, login: str, points: int = Form(...), reason: str = Form("manual")):
    admin = need_admin(request)
    if reason not in ("bug", "prototype", "rollback", "manual") or not -500 <= points <= 500:
        raise HTTPException(400, "Points between -500 and 500, reason bug, prototype, rollback or manual")
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM players WHERE login = ?", (login,)).fetchone():
            raise HTTPException(404, "No such player")
        xp.award(conn, login, points, reason, actor=admin)
    return RedirectResponse(f"/admin/p/{login}", status_code=303)


@app.get("/admin/p/{login}", response_class=HTMLResponse)
def admin_player(request: Request, login: str):
    need_admin(request)
    with db.connect() as conn:
        p = conn.execute("SELECT * FROM players WHERE login = ?", (login,)).fetchone()
        if not p:
            raise HTTPException(404, "No such player")
        login = p["login"]
        info = next(x for x in admin_players(conn) if x["login"] == login)
        sessions = conn.execute("SELECT s.*, v.game FROM sessions s JOIN versions v ON v.id = s.version "
                                "WHERE s.login = ? ORDER BY s.id DESC LIMIT 60", (login,)).fetchall()
        milestones = conn.execute("SELECT m.*, v.game FROM milestones m JOIN versions v ON v.id = m.version "
                                  "WHERE m.login = ? ORDER BY m.reached_at DESC LIMIT 60", (login,)).fetchall()
        ideas = conn.execute(f"SELECT s.*, {VOTES} AS votes FROM suggestions s WHERE s.login = ? ORDER BY s.id DESC",
                             (login,)).fetchall()
        game_ideas = conn.execute("SELECT i.*, r.kind FROM ideas i JOIN rounds r ON r.id = i.round WHERE i.login = ? "
                                  "ORDER BY i.id DESC", (login,)).fetchall()
        feed = [{**dict(e), "summary": event_summary(e)} for e in conn.execute(
            "SELECT * FROM events WHERE (actor = ? OR json_extract(data, '$.player') = ? OR json_extract(data, '$.author') = ?) "
            "AND type NOT IN ('BuildProgress') ORDER BY id DESC LIMIT 200", (login, login, login))]
        history = conn.execute("SELECT * FROM xp WHERE login = ? ORDER BY id DESC LIMIT 50", (login,)).fetchall()
    return page(request, "admin_player.html", p=info, sessions=sessions, milestones=milestones, ideas=ideas,
                game_ideas=game_ideas, feed=feed, history=history)
