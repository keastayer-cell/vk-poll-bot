import asyncio
import json

import pytest
from test_distribution import make_bot, message

from vk_poll_bot.api import VkApiError


@pytest.mark.parametrize("manual", [True, False])
def test_three_teams_once(tmp_path, manual):
    async def scenario():
        bot = make_bot(tmp_path, total=14, keepers=2)
        bot.settings.tournament_dir = tmp_path
        bot.api.names = {i: str(i) for i in range(1, 16)}
        bot.poll["voters"]["15"] = {"choice": "no", "name": "Viewer"}
        await message(bot, "/teams")
        team_ids = bot.state["team_distribution"]["teams"]
        key = bot.poll["poll_id"]
        if manual:
            await message(bot, "/close")
        else:
            await bot.close_poll()
        await bot.close_poll()
        config = json.loads((tmp_path / f"{key}.json").read_text())
        assert config["teams"] == team_ids
        assert config["admins"] == sorted(set(bot.settings.admin_ids))
        assert config["keepers"] == ["Игрок 1", "Игрок 2"]
        assert 15 in config["members"] and 15 not in config["eligible"]
        assert 1 in config["eligible"]
        assert "rating" not in json.dumps(config)
        buttons = [kbd for _, _, kbd in bot.api.sent if kbd and "open_app" in kbd]
        assert len(buttons) == 1
        action = json.loads(buttons[0])["buttons"][0][0]["action"]
        assert action["hash"] == f"cup={key}"
        assert action["app_id"] == 54969294
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["two", "none", "stale", "failed", "disabled"])
def test_no_tournament(tmp_path, case):
    async def scenario():
        bot = make_bot(tmp_path, total=12 if case == "two" else 14, keepers=2)
        if case != "disabled":
            bot.settings.tournament_dir = tmp_path
        key = bot.poll["poll_id"]
        if case != "none":
            await message(bot, "/teams")
        if case == "stale":
            bot.state["team_distribution"]["snapshot"]["poll_id"] = "previous"
        if case == "failed":
            async def fail(peer):
                raise RuntimeError("members unavailable")
            bot.api.conversation_members = fail
        await bot.close_poll()
        assert bool(bot.poll) == (case == "failed")
        assert not (tmp_path / f"{key}.json").exists()
        assert not any("open_app" in (kbd or "") for _, _, kbd in bot.api.sent)
    asyncio.run(scenario())


def test_button_rejected_falls_back_to_link(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path, total=14)
        bot.settings.tournament_dir = tmp_path
        key = bot.poll["poll_id"]
        await message(bot, "/teams")
        send = bot.api.send_message

        async def reject(peer, text, keyboard=None):
            if keyboard and "open_app" in keyboard:
                raise VkApiError("messages.send", {"error_code": 911})
            return await send(peer, text, keyboard)
        bot.api.send_message = reject
        await bot.close_poll()
        assert f"#cup={key}" in bot.api.sent[-1][1]
    asyncio.run(scenario())
