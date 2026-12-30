"""Guardrails the instructor changes on /admin without a deploy: kill switches and limits.

Stored in the `settings` table; a key that was never changed has its default here. Every change is an
AdminSettingChanged event (kept out of the public feed).
"""

import os
import re
from datetime import UTC, datetime, timedelta

from . import db

# key: (type, default, label, help)
SPEC: dict[str, tuple[type, object, str, str]] = {
    "builds_paused": (bool, False, "Pause the AI builder",
                      "The worker gets no jobs: no builds, prototypes or merges. Accepted ideas wait in the queue."),
    "builds_per_day": (int, 30, "AI builds per day (all games)",
                       "Builds, prototypes and merges started in the last 24 hours. When reached, the queue waits. 0 = no limit."),
    "auto_build_min_votes": (int, int(os.environ.get("AUTO_BUILD_MIN_VOTES", "2")), "Votes for an automatic build",
                             "Claude builds the top idea once it has this many votes, at least one of them from another player. 0 = only you send ideas to the builder."),
    "auto_builds_per_day": (int, int(os.environ.get("AUTO_BUILDS_PER_DAY", "5")), "Automatic builds per game per day",
                            "How many ideas Claude may pick by itself in one game in 24 hours."),
    "ideas_paused": (bool, False, "Pause new ideas",
                     "Players can still play and vote, but cannot post ideas, merge ideas, round ideas or new games."),
    "ideas_per_day_max": (int, 4, "Ideas per player per day (max)",
                          "A cap on top of the level limits (Player 1, Contributor 2, Builder 3, Architect+ 4)."),
    "open_ideas_max": (int, 5, "Open ideas per player",
                       "Ideas still waiting for votes. A player at the limit must wait until some are built or rejected. 0 = no limit."),
    "new_games": (bool, True, "Players may propose new games",
                  "The + card on the home page."),
    "new_game_xp": (int, 100, "XP to propose a new game", "Lifetime XP needed for the + card."),
    "new_game_days": (int, 7, "Days between a player's new games", "Failed attempts don't count."),
    "blocked_words": (str, "", "Blocked words",
                      "Comma-separated. Ideas and game proposals containing one of them are refused before they reach the AI."),
    "sign_in": (str, "open", "Who can sign in",
                "open: any GitHub account. roster: only logins in roster.json, the allowed list below and admins."),
    "allowed_logins": (str, "", "Also allowed to sign in", "Comma-separated GitHub logins, used when sign-in is roster."),
}
CHOICES = {"sign_in": ("open", "roster")}


def _parse(key: str, raw: str):
    kind = SPEC[key][0]
    if kind is bool:
        return raw in ("1", "true", "on", "yes")
    if kind is int:
        return max(0, int(raw))
    return raw


def get(conn, key: str):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return SPEC[key][1] if row is None else _parse(key, row["value"])


def all_(conn) -> dict:
    stored = {r["key"]: r for r in conn.execute("SELECT * FROM settings")}
    out = {}
    for key, (kind, default, label, help_) in SPEC.items():
        r = stored.get(key)
        out[key] = {"key": key, "type": kind.__name__, "value": _parse(key, r["value"]) if r else default,
                    "default": default, "label": label, "help": help_, "choices": CHOICES.get(key),
                    "changed_by": r["updated_by"] if r else None, "changed_at": r["updated_at"] if r else None}
    return out


def set_(conn, key: str, value, by: str) -> bool:
    """Store a setting. Returns True when the value changed."""
    if key not in SPEC:
        raise KeyError(key)
    kind = SPEC[key][0]
    if kind is bool:
        value = bool(value)
    elif kind is int:
        value = max(0, int(value))
    else:
        value = " ".join(str(value).split())[:2000]
        if key in CHOICES and value not in CHOICES[key]:
            raise ValueError(f"{key} must be one of {CHOICES[key]}")
    old = get(conn, key)
    if old == value:
        return False
    raw = ("1" if value else "0") if kind is bool else str(value)
    conn.execute("INSERT INTO settings (key, value, updated_by, updated_at) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_by = excluded.updated_by, "
                 "updated_at = excluded.updated_at", (key, raw, by, db.now()))
    db.emit(conn, "AdminSettingChanged", by, key=key, old=old, new=value)
    return True


def words(conn) -> list[str]:
    return [w.strip().lower() for w in get(conn, "blocked_words").split(",") if w.strip()]


def blocked_word(conn, *texts: str) -> str | None:
    """The first blocked word found in the texts (whole words, case-insensitive), or None."""
    blob = " ".join(texts).lower()
    for w in words(conn):
        if re.search(rf"(?<!\w){re.escape(w)}(?!\w)", blob):
            return w
    return None


# ---------- per-player restrictions ----------

LEVELS = ("muted", "banned")   # muted: may play, not post or vote. banned: cannot sign in.


def restriction(conn, login: str | None):
    """The player's active restriction row, or None. Expired ones count as lifted."""
    if not login:
        return None
    r = conn.execute("SELECT * FROM restrictions WHERE login = ?", (login,)).fetchone()
    if r and r["until"] and r["until"] <= db.now():
        return None
    return r


def restrict(conn, login: str, level: str, reason: str, by: str, days: int = 0) -> None:
    if level not in LEVELS:
        raise ValueError(f"level must be one of {LEVELS}")
    until = (datetime.now(UTC) + timedelta(days=days)).isoformat(timespec="seconds") if days > 0 else None
    reason = " ".join(reason.split())[:300]
    conn.execute("INSERT INTO restrictions (login, level, reason, until, by, at) VALUES (?, ?, ?, ?, ?, ?) "
                 "ON CONFLICT(login) DO UPDATE SET level = excluded.level, reason = excluded.reason, "
                 "until = excluded.until, by = excluded.by, at = excluded.at", (login, level, reason, until, by, db.now()))
    db.emit(conn, "AdminPlayerRestricted", by, player=login, level=level, reason=reason, until=until)


def lift(conn, login: str, by: str) -> bool:
    if conn.execute("DELETE FROM restrictions WHERE login = ?", (login,)).rowcount:
        db.emit(conn, "AdminPlayerRestrictionLifted", by, player=login)
        return True
    return False
