import base64
import hashlib
import hmac
import sqlite3
import time
from urllib.parse import urlencode

import pytest
from server import VersionConflict, identity, process

CONFIG = {
    "peer": 2000000001,
    "members": [1, 2, 3],
    "owner": 1,
    "eligible": [2],
    "players": [[], [], []],
    "poll": "trial",
}


def test_signed_identity():
    args = dict(vk_app_id="44", vk_user_id="2", vk_ts=int(time.time()))
    raw = urlencode(sorted(args.items()))
    mac = hmac.new(b"test", raw.encode(), hashlib.sha256).digest()
    signed = raw + "&sign=" + base64.urlsafe_b64encode(mac).decode().strip("=")
    assert identity(signed, "44", "test") == 2
    for bad in [signed.replace("user_id=2", "user_id=1"), signed + "&vk_user_id=1", ""]:
        with pytest.raises(PermissionError):
            identity(bad, "44", "test")


def test_roles_and_revisions():
    db = sqlite3.connect(":memory:")

    def send(uid, kind, rev, state=None):
        return process(db, CONFIG, uid, dict(kind=kind, rev=rev, state=state))

    with pytest.raises(PermissionError):
        process(db, CONFIG, 4)
    state = process(db, CONFIG, 1)["state"]
    db.execute("UPDATE cup SET scorer=1")
    db.commit()
    assert process(db, CONFIG, 2)["control"]
    assert not process(db, CONFIG, 3)["control"]
    for action in ["claim", "release"]:
        with pytest.raises(PermissionError):
            send(1, action, 0)
    with pytest.raises(PermissionError):
        send(3, "live", 0, state)
    match = dict(sides=[0, 2], goals=[], pending=None)
    state["current"] = match
    send(2, "live", 0, state)
    match["goals"].append(1)
    send(1, "live", 1, state)
    with pytest.raises(VersionConflict):
        send(2, "live", 1, state)
    assert process(db, CONFIG, 2)["state"]["current"]["goals"] == [1]
    match["goals"].pop()
    send(2, "live", 2, state)
    state["current"] = None
    state["matches"] = [match]
    send(1, "live", 3, state)
    match["goals"] = [1]
    send(2, "edit", 4, state)
    state["closed"] = True
    with pytest.raises(PermissionError):
        send(2, "live", 5, state)
    send(1, "live", 5, state)
    match["goals"] = [1, 0]
    with pytest.raises(PermissionError):
        send(2, "edit", 6, state)
    with pytest.raises(PermissionError):
        send(1, "live", 6, state)
    send(1, "edit", 6, state)
    assert process(db, CONFIG, 3)["state"] == state
    state["closed"] = False
    with pytest.raises(ValueError):
        send(1, "edit", 7, state)


def test_two_writers(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path = tmp_path / "test.sqlite"
    gate = Barrier(2)

    def write(uid):
        db = sqlite3.connect(path)
        view = process(db, CONFIG, uid)
        gate.wait(timeout=5)
        view["state"]["current"] = dict(sides=[0, uid], goals=[], pending=None)
        try:
            process(
                db, CONFIG, uid, dict(kind="live", rev=view["rev"], state=view["state"])
            )
            return "applied"
        except VersionConflict:
            return "conflict"
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(write, [1, 2])) == ["applied", "conflict"]


def test_real_poll_isolation(tmp_path, monkeypatch):
    import json

    import server

    monkeypatch.setattr(server, "MAIN_PEER", 2000000002)
    db = sqlite3.connect(":memory:")
    key = "a" * 32
    info = dict(CONFIG, peer=server.MAIN_PEER, poll=key, date="2026-12-10",
                players=[["black"], ["white"], ["red"]])
    (tmp_path / f"{key}.json").write_text(json.dumps(info))
    for invalid in ("../trial", "b"*32, "invalid"):
        with pytest.raises(PermissionError):
            server.resolve_cup(invalid, 2, CONFIG, tmp_path, server.MAIN_PEER)
    assert server.resolve_cup("latest", 2, CONFIG, tmp_path, server.MAIN_PEER) == info
    assert server.resolve_cup("trial", 2, CONFIG, tmp_path, server.MAIN_PEER) == CONFIG
    with pytest.raises(PermissionError):
        process(db, info, 55)
    data = process(db, info, 2)
    assert data["cup"] == key
    data["state"]["current"] = dict(sides=[1, 0], goals=[], pending=None)
    process(db, info, 2, {"kind":"live", "rev":0, "state":data["state"]})
    assert process(db, CONFIG, 1)["state"]["current"] is None


def test_squad_names_for_players_and_keepers():
    db = sqlite3.connect(":memory:")
    info = dict(CONFIG, players=[["Иван Петров", "Гость"], ["Лев Соколов-Смирнов"],
                                 ["Денис де Соуза"]], keepers=["Пётр Орлов"])
    for uid in info["members"]:
        result = process(db, info, uid)
        assert result["players"] == [["Петров", "Гость"], ["Соколов-Смирнов"], ["де Соуза"]]
        assert result["keepers"] == ["Орлов"]
    assert info["players"][0][0] == "Иван Петров"
    assert info["keepers"] == ["Пётр Орлов"]


def test_admin_closes_owner_reopens_without_changing_scores():
    db = sqlite3.connect(":memory:")
    cfg = dict(CONFIG, members=[1, 2, 3, 4], admins=[4], eligible=[2, 4])

    def action(uid, rev, kind, **kwargs):
        return process(db, cfg, uid, dict(kind=kind, rev=rev, **kwargs))

    match = dict(sides=[0, 1], goals=[0, 1, 0], pending=None)
    action(2, 0, "live", state=dict(current=match, matches=[], closed=False))
    played = dict(current=None, matches=[match], closed=False)
    action(2, 1, "live", state=played)
    closed = dict(played, closed=True)
    for uid in [2, 3]:
        assert not process(db, cfg, uid)["canClose"]
        with pytest.raises(PermissionError):
            action(uid, 2, "live", state=closed)
    assert process(db, cfg, 4)["canClose"]
    assert process(db, cfg, 1)["canClose"]
    action(4, 2, "live", state=closed)
    for uid in [2, 3, 4]:
        with pytest.raises(PermissionError):
            action(uid, 3, "reopen")
    with pytest.raises(VersionConflict):
        action(1, 2, "reopen")
    with pytest.raises(ValueError):
        action(1, 3, "reopen", state=played)
    assert action(1, 3, "reopen")["state"] == played
    assert process(db, cfg, 2)["control"]
    with pytest.raises(PermissionError):
        action(1, 4, "reopen")


def test_vote_requires_vk_launch_and_never_accepts_client_identity(monkeypatch, tmp_path):
    import server

    monkeypatch.setattr(server, "APP", "54969294", raising=False)
    monkeypatch.setattr(server, "SECRET", "test", raising=False)
    args = dict(vk_app_id=server.APP, vk_user_id="20", vk_ts=int(time.time()))
    raw = urlencode(sorted(args.items()))
    mac = hmac.new(b"test", raw.encode(), hashlib.sha256).digest()
    signed = raw + "&sign=" + base64.urlsafe_b64encode(mac).decode().strip("=")
    key = "A" * 22
    for bad in ("", signed.replace("user_id=20", "user_id=21")):
        with pytest.raises(PermissionError):
            server.vote_request(key, bad, None, tmp_path, 42)
    for payload in ({"user_id": 22, "choice": "yes", "expected": None},
                    {"choice": "close", "expected": None}, {}):
        with pytest.raises(ValueError):
            server.vote_request(key, signed, payload, tmp_path, 42)
    with pytest.raises(ValueError):
        server.vote_request("latest", signed, None, tmp_path, 42)


def test_vote_http_distinguishes_login_from_bot_unavailable(monkeypatch, tmp_path):
    from unittest.mock import Mock

    import server

    monkeypatch.setattr(server, "APP", "54969294", raising=False)
    monkeypatch.setattr(server, "SECRET", "test", raising=False)
    monkeypatch.setattr(server, "POLL_DIR", tmp_path)
    monkeypatch.setattr(server, "MAIN_PEER", 42)
    req = Mock(path="/state?vote=" + "A" * 22, headers={})
    server.Handler.api(req, "/state", False)
    req.reply.assert_called_once_with(403, {})
    req.reply.reset_mock()
    raw = urlencode(sorted(dict(vk_app_id=server.APP, vk_user_id="20", vk_ts=int(time.time())).items()))
    mac = hmac.new(b"test", raw.encode(), hashlib.sha256).digest()
    req.headers["X-VK-Launch"] = raw + "&sign=" + base64.urlsafe_b64encode(mac).decode().strip("=")
    server.Handler.api(req, "/state", False)
    req.reply.assert_called_once_with(503, {})
