"""VK tournaments for closed polls and the original isolated trial."""

import base64
import hashlib
import hmac
import json
import os
import re
import socket
import sqlite3
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

BASE = Path(__file__).parent
DB = Path(os.getenv("STATE_DIRECTORY", ".")) / "cup.sqlite"
POLL_DIR = Path(os.getenv("TOURNAMENT_DIR", "/var/lib/vk-cup-polls"))
MAIN_PEER = int(os.getenv("TOURNAMENT_PEER", "0"))
INITIAL = {"current": None, "matches": [], "closed": False}


def identity(query, app_id, secret):
    if not app_id or not secret:
        raise PermissionError
    pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=64)
    fields = dict(pairs)
    if len(fields) != len(pairs) or fields.get("vk_app_id") != app_id:
        raise PermissionError
    raw = urlencode(sorted((k, v) for k, v in pairs if k.startswith("vk_")))
    digest = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b"=")
    if not hmac.compare_digest(expected, fields.get("sign", "").encode()):
        raise PermissionError
    if not -60 <= time.time() - int(fields.get("vk_ts", 0)) <= 21600:
        raise PermissionError
    return int(fields.get("vk_user_id", 0))


def valid_match(m):
    if not isinstance(m, dict) or set(m) != {"sides", "goals", "pending"}:
        return False
    sides, goals = m["sides"], m["goals"]
    return (
        isinstance(sides, list)
        and len(sides) == 2
        and all(type(i) is int and 0 <= i < 3 for i in sides)
        and sides[0] != sides[1]
        and isinstance(goals, list)
        and all(type(i) is int and i in (0, 1) for i in goals)
        and m["pending"] in (None, "change")
    )


def validate(old, new, kind):
    if not isinstance(new, dict) or set(new) != set(INITIAL):
        raise ValueError
    current, matches = new["current"], new["matches"]
    if type(new["closed"]) is not bool or not isinstance(matches, list):
        raise ValueError
    if current is not None and (
        not valid_match(current) or current["pending"] is not None
    ):
        raise ValueError
    if not all(valid_match(m) and m["pending"] is None for m in matches):
        raise ValueError
    prior = old["matches"]
    if kind == "edit":
        if (
            new["closed"] != old["closed"]
            or current != old["current"]
            or len(matches) != len(prior)
            or sum(a != b for a, b in zip(matches, prior)) > 1
        ):
            raise ValueError
    elif kind != "live" or old["closed"]:
        raise PermissionError
    elif new["closed"]:
        if current or old["current"] or not matches or matches != prior:
            raise ValueError
    elif matches != prior:
        if not old["current"] or current or matches != prior + [old["current"]]:
            raise ValueError


class VersionConflict(Exception):
    """The submitted version is stale."""


def resolve_cup(key, uid, trial, directory, peer):
    if key in ("", "trial"):
        return trial
    if key == "latest":
        paths = sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for path in paths:
            if re.fullmatch("[0-9a-f]{32}", path.stem):
                config = resolve_cup(path.stem, uid, trial, directory, peer)
                if uid in config["members"]:
                    return config
        return trial
    if not re.fullmatch("[0-9a-f]{32}", key) or peer <= 0:
        raise PermissionError
    try:
        config = json.loads((directory / f"{key}.json").read_text())
    except FileNotFoundError:
        raise PermissionError from None
    if (config["poll"] != key or config["peer"] != peer or len(config["players"]) != 3
            or not all(config["players"])):
        raise PermissionError
    return config


def squad_name(name):
    """VK profiles use first_name + last_name. Keep single guest labels intact."""
    parts = name.strip().split(maxsplit=1)
    return parts[-1] if parts else ""


def process(db, config, uid, data=None):
    if uid <= 0 or uid not in config["members"] or config["peer"] not in (2000000001, MAIN_PEER):
        raise PermissionError
    owner = uid == config["owner"]
    manager = owner or uid in config.get("admins", [])
    eligible = manager or uid in config["eligible"]
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS cup(id TEXT PRIMARY KEY, rev INT, scorer INT, doc TEXT)"
        )
        key = config["poll"]
        db.execute(
            "INSERT OR IGNORE INTO cup VALUES(?,0,0,?)", (key, json.dumps(INITIAL))
        )
        # Keep the legacy scorer column for existing SQLite files and rollback.
        rev, doc = db.execute("SELECT rev,doc FROM cup WHERE id=?", (key,)).fetchone()
        state = json.loads(doc)
        if state["current"]:
            state["current"]["pending"] = None
        if data is not None:
            if not isinstance(data, dict) or type(data.get("rev")) is not int:
                raise ValueError
            kind = data.get("kind")
            if not eligible or kind not in ("live", "edit", "reopen"):
                raise PermissionError
            if data["rev"] != rev:
                raise VersionConflict
            if kind == "reopen":
                if not owner or not state["closed"]:
                    raise PermissionError
                # Only the flag changes. Never accept replacement scores on reopen.
                if set(data) != {"kind", "rev"}:
                    raise ValueError
                state["closed"] = False
            else:
                if state["closed"] and (not owner or kind != "edit"):
                    raise PermissionError
                validate(state, data.get("state"), kind)
                if data["state"]["closed"] and not state["closed"] and not manager:
                    raise PermissionError
                state = data["state"]
            rev += 1
            db.execute(
                "UPDATE cup SET rev=?,scorer=0,doc=? WHERE id=?",
                (rev, json.dumps(state), key),
            )
    return dict(
        state=state,
        rev=rev,
        owner=owner,
        canClose=manager and not state["closed"],
        control=eligible and not state["closed"],
        players=[[squad_name(name) for name in team] for team in config["players"]],
        cup=key if "date" in config else "trial",
        date=config.get("date"),
        keepers=[squad_name(name) for name in config.get("keepers", [])],
        keeperTeam=config.get("keeper_team"),
    )


def vote_request(key, launch, payload, directory, peer):
    # Never accept user identity, peer or a replacement roster from the client.
    uid = identity(launch, APP, SECRET)
    if uid <= 0 or peer <= 0 or APP != "54969294":
        raise PermissionError
    if not re.fullmatch(r"[A-Za-z0-9_-]{22}", key):
        raise ValueError
    if payload is not None and (
        not isinstance(payload, dict) or set(payload) != {"choice", "expected"}
        or payload["choice"] not in ("yes", "no", "cancel")
        or payload["expected"] not in (None, "yes", "no")
    ):
        raise ValueError
    request = dict(key=key, user_id=uid, peer=peer, action=payload)
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(12)
            client.connect(str(directory / "vote.sock"))
            client.sendall(json.dumps(request).encode() + b"\n")
            with client.makefile("rb") as stream:
                raw = stream.readline(16384)
    except OSError as error:
        raise ConnectionError from error
    if not raw.endswith(b"\n"):
        raise ConnectionError
    return json.loads(raw)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Do not log signed URLs.

    def reply(self, code, data, content="application/json"):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            return self.reply(200, {"ready": bool(APP and SECRET)})
        if path == "/":
            return self.reply(200, PAGE, "text/html; charset=utf-8")
        self.api(path, False)

    def do_POST(self):
        self.api(urlsplit(self.path).path, True)

    def api(self, path, writing):
        if path != "/state":
            return self.reply(404, {})
        try:
            launch = self.headers.get("X-VK-Launch", "")
            pairs = parse_qsl(urlsplit(self.path).query, keep_blank_values=True)
            query = dict(pairs)
            if "vote" in query and len(pairs) != 1:
                raise ValueError
            if "vote" not in query:
                uid = identity(launch, APP, SECRET)
                key = query.get("cup", "")
                if writing and key == "latest":
                    raise PermissionError
                config = resolve_cup(key, uid, CONFIG, POLL_DIR, MAIN_PEER)
            payload = None
            if writing:
                size = int(self.headers.get("Content-Length", "0"))
                if (
                    not 0 < size <= 262144
                    or self.headers.get_content_type() != "application/json"
                ):
                    raise ValueError
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    raise ValueError
            if "vote" in query:
                try:
                    result = vote_request(query["vote"], launch, payload, POLL_DIR, MAIN_PEER)
                except ConnectionError:
                    return self.reply(503, {})
                return self.reply(409 if result.get("conflict") else 200, result)
            with closing(sqlite3.connect(DB)) as db:
                try:
                    result = process(db, config, uid, payload)
                except VersionConflict:
                    return self.reply(409, process(db, config, uid))
            self.reply(200, result)
        except PermissionError:
            self.reply(403, {})
        except (TypeError, ValueError, RecursionError):
            self.reply(400, {})


if __name__ == "__main__":
    CONFIG = json.loads(
        (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "trial.json").read_text()
    )
    APP = os.environ.get("VK_APP_ID")
    SECRET = os.environ.get("VK_APP_SECRET")
    PAGE = (BASE / "web.html").read_bytes()
    ThreadingHTTPServer(("127.0.0.1", 18764), Handler).serve_forever()
