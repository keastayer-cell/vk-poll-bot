import asyncio
import json
from unittest.mock import Mock, patch

import pytest
from fakes import FakeApi, make_settings

from vk_poll_bot.mini_vote import verify_cup_process, vote_key, vote_url
from vk_poll_bot.service import PollService
from vk_poll_bot.storage import JsonStateRepository


def test_shared_mini_vote(tmp_path):
    async def scenario():
        api = FakeApi()
        repo = JsonStateRepository(tmp_path / "state.json")
        bot = PollService(api, make_settings(tmp_path), repo)
        bot.mini_vote_enabled = True
        await bot.create_poll("2026-12-21")
        poll = bot.poll
        key = vote_key(poll["poll_id"])
        assert len(key) == 22
        label = "↪ Переслали опрос?  Открыть →"
        assert api.sent[0][1].splitlines()[-1] == label
        assert "https://" not in api.sent[0][1]
        assert api.sent_links[0] == vote_url(poll)
        assert "/vote" not in api.sent[0][1] and poll["poll_id"] not in api.sent[0][1]
        assert json.loads(api.sent[0][2])["buttons"][0][0]["action"]["label"] == "✅ ИДУ"

        async def request(choice=None, expected=None):
            action = {"choice": choice, "expected": expected} if choice else None
            return await bot.mini_vote(key, 20, bot.settings.peer_id, action)

        first = await request()
        assert first == dict(date=poll["poll_date"], total=0, question=poll["question"],
                             choice=None, conflict=False)
        assert not poll["voters"]
        a, b = await asyncio.gather(request("yes"), request("no"))
        assert a["total"] == 1 and b["conflict"] and b["choice"] == "yes"
        assert len(poll["voters"]) == 1 and "20" in bot.state["players"]
        assert api.edited[-1][:2] == (bot.settings.peer_id, poll["message_id"])
        assert api.edited[-1][3].endswith(label)
        assert api.edited_links[-1] == vote_url(poll)
        poll["show_roster"] = True
        await bot._refresh_poll_message()
        assert api.edited[-1][3].endswith(label)
        assert api.edited_links[-1] == vote_url(poll)
        assert (await request("cancel", "no"))["conflict"]
        assert (await request("cancel", "yes"))["choice"] is None
        await bot.handle_vote_event({"object": {
            "user_id": 20, "peer_id": bot.settings.peer_id,
            "payload": {"choice": "no", "poll_id": poll["poll_id"], "command": "vote",
                        "poll_date": poll["poll_date"]},
        }})
        assert (await request())["choice"] == "no"
        with pytest.raises(ValueError):
            await bot.mini_vote(key, 20, 999)
        with pytest.raises(ValueError):
            await request("other")
        poll["is_open"] = False
        assert (await request("cancel", "no")) == {"closed": True}
        await bot._refresh_poll_message()
        assert label not in api.edited[-1][3] and api.edited_links[-1] is None
        await bot.create_poll("2026-12-21", force=True)
        assert (await request("yes")) == {"closed": True}
        assert not bot.poll["voters"]

    asyncio.run(scenario())


def test_socket_rejects_another_local_process():
    import socket
    import struct

    sock = Mock()
    with patch.object(socket, "SO_PEERCRED", 17, create=True), patch("pwd.getpwnam") as user:
        user.return_value.pw_uid = 333
        sock.getsockopt.return_value = struct.pack("3i", 1, 444, 333)
        with pytest.raises(PermissionError):
            verify_cup_process(sock)
        sock.getsockopt.return_value = struct.pack("3i", 1, 333, 444)
        verify_cup_process(sock)


def test_signed_vote_round_trip(tmp_path):
    import base64
    import hashlib
    import hmac
    import importlib.util
    import tempfile
    import time
    from pathlib import Path

    from vk_poll_bot.mini_vote import start_vote_server

    source = Path(__file__).resolve().parents[1] / "tournament/server.py"
    spec = importlib.util.spec_from_file_location("cup_api", source)
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    api.APP, api.SECRET = "54969294", "local-test-only"
    launch = f"vk_app_id={api.APP}&vk_ts={int(time.time())}&vk_user_id=25"
    mac = hmac.new(api.SECRET.encode(), launch.encode(), hashlib.sha256).digest()
    signed = launch + "&sign=" + base64.urlsafe_b64encode(mac).decode().rstrip("=")

    async def scenario(directory):
        settings = make_settings(tmp_path)
        repo = JsonStateRepository(tmp_path / "state.json")
        bot = PollService(FakeApi(), settings, repo)
        await bot.create_poll("2026-12-21")
        key = vote_key(bot.poll["poll_id"])
        # The local test process is not the production systemd user.
        with patch("vk_poll_bot.mini_vote.verify_cup_process") as check:
            async with await start_vote_server(bot, directory):
                result = await asyncio.to_thread(
                    api.vote_request, key, signed, {"choice": "yes", "expected": None},
                    directory, settings.peer_id,
                )
                check.assert_called_once()
                assert result["total"] == 1 and result["choice"] == "yes"
                assert set(repo.load()["current_poll"]["voters"]) == {"25"}
                assert "players" not in result and "voters" not in result

    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        asyncio.run(scenario(Path(folder)))
