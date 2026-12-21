from __future__ import annotations

import asyncio
import inspect
import logging
from copy import deepcopy
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from .api import VkApiError
from .attendance import poll_counts_for_attendance, record_closed_poll, statistics_text
from .config import DEFAULT_RATING_OWNER_ID
from .keyboards import decode_payload, poll_keyboard
from .mini_vote import vote_key, vote_url
from .models import new_poll_state, normalize_state
from .ratings import format_rating, parse_rating
from .team_selection import (
    HISTORY_LIMIT,
    NoAlternative,
    TeamSelection,
    distribution_teams,
    partition,
    valid_teams,
)
from .teams import (
    add_alias,
    find_player,
    link_guest_players,
    matching_guests,
    name_key,
    poll_players,
    teams_text,
)
from .text_tables import player_row
from .tournament import APP_ID, create_tournament, tournament_keyboard
from .votes import (
    add_manual_vote,
    counts,
    evaluate_threshold,
    format_status,
    parse_plus_one,
    rated_name,
    remove_manual_vote,
    remove_vote,
    set_vote,
)

TIME_KEYS = {
    "poll": ("poll_hour", "poll_minute", "запуск опроса"),
    "deadline": ("deadline_hour", "deadline_minute", "дедлайн"),
    "close": ("close_hour", "close_minute", "закрытие"),
    "remind_mon": ("remind_mon_hour", "remind_mon_minute", "напоминание в понедельник"),
    "remind_thu": ("remind_thu_hour", "remind_thu_minute", "напоминание в четверг"),
}
DAY_KEYS = {
    "poll": "poll_days",
    "deadline": "deadline_days",
    "close": "close_days",
    "remind_mon": "remind_mon_days",
    "remind_thu": "remind_thu_days",
}
VALID_DAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
RU_WEEKDAYS = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)
RU_MONTHS = (
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


class PollService:
    def __init__(self, api, settings, repository, logger: logging.Logger | None = None):
        self.api = api
        self.settings = settings
        self.repository = repository
        self.logger = logger or logging.getLogger(__name__)
        self.state = normalize_state(repository.load(), settings.initial_schedule)
        self.lock = asyncio.Lock()
        self.mini_vote_enabled = False
        self.pending_announcements: set[int] = set()
        self.reschedule_callback = None

    @property
    def poll(self) -> dict | None:
        return self.state.get("current_poll")

    @property
    def schedule(self) -> dict:
        return self.state["schedule"]

    def save(self) -> None:
        self.repository.save(self.state)

    def now(self) -> datetime:
        return datetime.now(ZoneInfo(self.settings.timezone))

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.settings.admin_ids

    def can_edit_ratings(self, user_id: int) -> bool:
        # The test runtime also accepts the older production Settings object.
        return user_id == getattr(self.settings, "rating_owner_id", DEFAULT_RATING_OWNER_ID)

    async def _link_poll_guests(self, names: list[str] | None = None) -> bool:
        """Called with the service lock held; avoid API requests when no guest matches."""
        if names is None:
            names = [v["name"] for v in (self.poll or {}).get("voters", {}).values()]
        if not any(matching_guests(self.state["players"], name) for name in names):
            return False
        members = await self.api.conversation_members(self.settings.peer_id)
        linked = link_guest_players(self.state["players"], members)
        if linked:
            self.save()
        return bool(linked)

    def team_snapshot(self, poll: dict) -> dict | None:
        try:
            roster = sorted(poll_players(poll, self.state["players"]), key=lambda p: p["id"])
        except ValueError:
            return None
        snapshot = {"poll_id": poll["poll_id"], "players": roster,
                    "kit_colors": "black_white_red"}
        pair = getattr(self.settings, "team_separate_pair", ())
        if pair and set(pair) <= {player["id"] for player in roster}:
            snapshot["separate_pair"] = sorted(pair)
        if len(roster) == 16:
            snapshot["lineup_format"] = "full_squads"
        elif len(roster) in {14, 15} and sum(p["position"] == "field" for p in roster) == 12:
            snapshot["lineup_format"] = "three_four_a_side"
        elif len(roster) == 14 and sum(p["position"] == "goalkeeper" for p in roster) == 3:
            snapshot["lineup_format"] = "insufficient_fields_for_three_teams"
        if self.state.get("rating_order") == "lower":
            snapshot["rating_order"] = "lower"
        return snapshot

    def prepare_teams(
        self, poll: dict, previous: list[list[str]] | None = None
    ) -> tuple[str, list[list[str]]]:
        variants = poll.get("team_variants", {})
        shown = (variants.get("teams", [])
                 if variants.get("snapshot") == self.team_snapshot(poll) else [])
        selection = TeamSelection(
            history=[entry["teams"] for entry in self.state["team_history"]], previous=previous,
            shown=shown,
        )
        text = teams_text(
            poll, self.state["players"],
            lower_is_stronger=self.state.get("rating_order") == "lower",
            selection=selection,
            separate_pair=getattr(self.settings, "team_separate_pair", ()),
        )
        return text, selection.teams

    def remember_team_variant(self, poll: dict, snapshot: dict | None, teams: list) -> None:
        if snapshot is None or snapshot != self.team_snapshot(poll) or not valid_teams(teams):
            return
        variants = poll.get("team_variants", {})
        if variants.get("snapshot") != snapshot:
            variants = {"snapshot": snapshot, "teams": []}
            poll["team_variants"] = variants
        if partition(teams) not in {partition(item) for item in variants["teams"]}:
            variants["teams"].append(deepcopy(teams))

    async def publish_teams(
        self, poll: dict, text: str, teams: list[list[str]] | None = None
    ) -> None:
        sent = await self._send(self.settings.peer_id, text)
        poll["teams_requested"] = True
        if teams is not None:
            self.remember_team_variant(poll, self.team_snapshot(poll), teams)
        self.state["team_distribution"] = {
            "snapshot": self.team_snapshot(poll), "poll": deepcopy(poll), "text": text,
            "message_id": sent.message_id,
            "conversation_message_id": sent.conversation_message_id, "random_id": sent.random_id,
        }
        if teams is not None:
            self.state["team_distribution"]["teams"] = teams
        self.save()

    async def refresh_teams(
        self, reason: str, *, force: bool = False, rebuild: bool = True
    ) -> None:
        """Called under the service lock; remove the old snapshot before publishing another."""
        # Closed polls keep their published teams; player edits apply to future polls.
        # Remove the explicitly unsupported 11-field/3-keeper lineup even after closure.
        # A new poll can still remove the previous message with rebuild=False.
        if rebuild and (not self.poll or not self.poll.get("is_open")):
            snapshot = self.team_snapshot(self.poll) if self.poll else None
            if (snapshot or {}).get("lineup_format") != "insufficient_fields_for_three_teams":
                return
        distribution = self.state.get("team_distribution")
        if not distribution:
            if rebuild and self.poll and self.poll.get("teams_requested"):
                try:
                    text, teams = self.prepare_teams(self.poll)
                except ValueError:
                    return
                if text.startswith("⚽ КОМАНДА"):
                    await self.publish_teams(self.poll, text, teams)
            return
        poll = self.poll or distribution["poll"]
        if not force and not distribution.get("invalidated") and (
            self.team_snapshot(poll) == distribution["snapshot"]
        ):
            return
        # Decide before deleting anything: a failed redraw must preserve the old lineup.
        text, teams = "", []
        if rebuild:
            previous = None
            if force:
                previous = distribution_teams({**distribution, "invalidated": False})
                if previous is None:
                    await self._send(
                        self.settings.peer_id,
                        "⚠️ Не удалось однозначно определить прежние составы. "
                        "Пересборка не выполнена, старое сообщение сохранено.",
                    )
                    return
            try:
                text, teams = self.prepare_teams(poll, previous)
            except NoAlternative as error:
                await self._send(self.settings.peer_id, str(error))
                return
            except ValueError as error:
                text = str(error)
            if previous is not None:
                # Seed the current lineup on upgrade, before its message is removed.
                # The poll keeps this across restarts and retries of failed publication.
                self.remember_team_variant(poll, distribution["snapshot"], previous)
        distribution["invalidated"] = True
        distribution["reason"] = reason
        distribution["rebuild"] = rebuild
        self.save()
        ids = {key: int(distribution.get(key, 0))
               for key in ("message_id", "conversation_message_id")}
        if not any(ids.values()):
            # message_reply will supply IDs and finish cleanup, without creating duplicates.
            await self._send(self.settings.peer_id, f"⚠️ Команды больше неактуальны: {reason}")
            return
        try:
            await self.api.delete_message(self.settings.peer_id, **ids)
            action = "Старое распределение удалено."
        except (VkApiError, ValueError) as error:
            self.logger.warning("Не удалось удалить команды: %s", error)
            try:
                await self.api.edit_message(
                    self.settings.peer_id, f"⚠️ РАСПРЕДЕЛЕНИЕ НЕАКТУАЛЬНО\n{reason}", **ids,
                )
                action = "Старое распределение помечено как неактуальное."
            except VkApiError:
                await self._send(
                    self.settings.peer_id,
                    f"⚠️ Команды больше неактуальны: {reason}\n"
                    "VK не разрешил удалить или изменить сообщение. "
                    "После устранения проблемы вызовите /teams.",
                )
                return
        self.state["team_distribution"] = None
        self.save()
        await self._send(self.settings.peer_id, f"⚠️ {reason}\n{action}")
        if rebuild:
            if text.startswith("⚽ КОМАНДА"):
                await self.publish_teams(poll, text, teams)
            else:
                await self._send(
                    self.settings.peer_id, f"Новое распределение пока невозможно. {text}"
                )

    def _poll_links(self, poll: dict) -> dict[str, str]:
        if self.mini_vote_enabled and poll.get("is_open"):
            return {"footer_url": vote_url(poll)}
        return {}

    def render_poll(self, poll: dict | None = None) -> str:
        poll = poll or self.poll
        if poll is None:
            return "Активного опроса нет."
        try:
            poll_date = datetime.strptime(poll["poll_date"], "%Y-%m-%d")
            date_text = (
                f"{RU_WEEKDAYS[poll_date.weekday()]}, {poll_date.day} {RU_MONTHS[poll_date.month]}"
            )
        except (KeyError, TypeError, ValueError):
            date_text = str(poll.get("poll_date", ""))
        result = counts(poll)
        if poll.get("show_roster"):
            yes_names = [
                rated_name(voter["name"], self.state["players"], key)
                for key, voter in poll.get("voters", {}).items()
                if voter.get("choice") == "yes"
            ]
            guest_names = [
                rated_name(vote["label"], self.state["players"])
                for vote in poll.get("manual_yes_voters", {}).values()
            ]
            no_names = [
                voter["name"]
                for voter in poll.get("voters", {}).values()
                if voter.get("choice") == "no"
            ]

            def numbered(names: list[str]) -> list[str]:
                return [f"{index}. {name}" for index, name in enumerate(names, 1)] or ["—"]

            roster = [
                f"✅ Идут ({result.yes}):",
                *numbered(yes_names),
                "",
                f"➕ Приглашённые ({result.manual_yes}):",
                *numbered(guest_names),
                "",
                f"❌ Не идут ({result.no}):",
                *numbered(no_names),
            ]
        else:
            roster = [
                f"✅ Идут: {result.yes}",
                f"➕ Приглашённые: {result.manual_yes}",
                f"❌ Не идут: {result.no}",
            ]
        if result.total_yes >= self.settings.yes_threshold:
            progress = f"🔥 Команда собрана: {result.total_yes} / {self.settings.yes_threshold}"
        else:
            missing = self.settings.yes_threshold - result.total_yes
            progress = (
                f"👥 Собрано: {result.total_yes} / {self.settings.yes_threshold}"
                f"  ·  Не хватает: {missing}"
            )
        if poll.get("is_open"):
            heading = f"⚽ {poll['question']}"
        else:
            heading = "🏁 Голосование завершено"
        lines = [heading, f"📅 {date_text}", "", *roster, "", progress]
        if self._poll_links(poll):
            lines.append("↪ Переслали опрос?  Открыть →")
        return "\n".join(lines)

    async def _replace_pinned_message(
        self, *, message_id: int = 0, conversation_message_id: int = 0
    ) -> None:
        if not (message_id or conversation_message_id):
            return
        try:
            await self.api.unpin_message(self.settings.peer_id)
        except Exception as error:
            self.logger.warning("Не удалось открепить предыдущее сообщение: %s", error)
        try:
            await self.api.pin_message(
                self.settings.peer_id,
                message_id=message_id,
                conversation_message_id=0 if message_id else conversation_message_id,
            )
        except Exception as error:
            self.logger.warning("Не удалось закрепить новый опрос: %s", error)
        else:
            self.logger.info(
                "Новый опрос закреплён: message_id=%s, cmid=%s",
                message_id,
                conversation_message_id,
            )

    async def _send(self, peer_id: int, text: str):
        return await self.api.send_message(peer_id, text)

    async def _notify_admins(self, text: str) -> None:
        for admin_id in self.settings.admin_ids:
            try:
                await self._send(admin_id, text)
            except Exception as error:
                self.logger.warning("Не удалось уведомить admin_id=%s: %s", admin_id, error)

    async def _send_threshold_events(self, poll: dict) -> None:
        for event in evaluate_threshold(poll, self.settings.yes_threshold):
            if event.audience == "chat":
                await self._send(self.settings.peer_id, event.text)
            else:
                await self._notify_admins(event.text)

    async def _refresh_poll_message(self, poll: dict | None = None) -> None:
        poll = poll or self.poll
        if not poll or not (poll.get("message_id") or poll.get("conversation_message_id")):
            return
        keyboard = poll_keyboard(
            poll["poll_date"],
            poll_id=poll["poll_id"],
            disabled=not poll.get("is_open", False),
            show_roster=bool(poll.get("show_roster")),
        )
        message_id = int(poll.get("message_id", 0))
        conversation_message_id = 0 if message_id else int(poll.get("conversation_message_id", 0))
        await self.api.edit_message(
            int(poll["peer_id"]),
            self.render_poll(poll),
            keyboard,
            message_id=message_id,
            conversation_message_id=conversation_message_id,
            **self._poll_links(poll),
        )

    async def repair_poll_buttons(self, reply_peer_id: int) -> None:
        async with self.lock:
            poll = self.poll
            if not poll or not poll.get("is_open"):
                result = "Открытого опроса нет. Восстанавливать кнопки не нужно."
            elif not (poll.get("message_id") or poll.get("conversation_message_id")):
                result = "Не найдено сообщение текущего опроса. Кнопки восстановить не удалось."
            else:
                try:
                    await self._refresh_poll_message(poll)
                except (VkApiError, httpx.HTTPError) as error:
                    self.logger.warning(
                        "Не удалось восстановить кнопки: %s, VK code=%s",
                        type(error).__name__, getattr(error, "code", None),
                    )
                    result = "Не удалось восстановить кнопки через VK. Попробуйте /repair позже."
                else:
                    result = ("Кнопки текущего опроса восстановлены. "
                              "Голоса и приглашённые сохранены.")
        await self._send(reply_peer_id, result)

    async def restore_active_poll(self) -> None:
        async with self.lock:
            try:
                await self._link_poll_guests()
            except Exception as error:
                self.logger.warning("Не удалось связать записи приглашённых: %s", error)
            await self.refresh_teams("Состав или рейтинги изменились после перезапуска.")
        poll = self.poll
        if not poll or not poll.get("is_open"):
            return
        try:
            await self._refresh_poll_message(poll)
        except Exception as error:
            self.logger.warning("Не удалось восстановить карточку активного опроса: %s", error)
        await self._replace_pinned_message(
            message_id=int(poll.get("message_id", 0)),
            conversation_message_id=int(poll.get("conversation_message_id", 0)),
        )

    async def create_poll(self, poll_date: str | None = None, force: bool = False) -> bool:
        if self.settings.peer_id <= 0:
            raise RuntimeError("VK_PEER_ID не настроен; отправьте /where в тестовом чате")
        target_date = poll_date or self.now().strftime("%Y-%m-%d")
        async with self.lock:
            current = self.poll
            if (
                current
                and current.get("is_open")
                and current.get("poll_date") == target_date
                and not force
            ):
                return False
            if current and current.get("is_open"):
                if not await self._archive_closed_poll(current):
                    return False
                try:
                    await self._refresh_poll_message(current)
                except Exception as error:
                    self.logger.warning("Не удалось закрыть предыдущий опрос: %s", error)
            await self.refresh_teams("Создан новый опрос.", force=True, rebuild=False)
            poll = new_poll_state(target_date, self.settings.poll_question, self.settings.peer_id)
            sent_message = await self.api.send_message(
                self.settings.peer_id,
                self.render_poll(poll),
                poll_keyboard(target_date, poll_id=poll["poll_id"]),
                **self._poll_links(poll),
            )
            poll["message_id"] = sent_message.message_id
            poll["conversation_message_id"] = sent_message.conversation_message_id
            poll["random_id"] = sent_message.random_id
            self.state["current_poll"] = poll
            self.save()
            if sent_message.message_id or sent_message.conversation_message_id:
                await self._replace_pinned_message(
                    message_id=sent_message.message_id,
                    conversation_message_id=sent_message.conversation_message_id,
                )
            else:
                self.logger.info("VK пока не вернул ID опроса; ожидаю событие message_reply")
            try:
                await self._send(
                    self.settings.peer_id,
                    "Я создал опрос — проголосуйте.\n\n"
                    "Если хотите пригласить человека на игру, напишите в чат:\n"
                    "+1 ФИО\n\n"
                    "Например: +1 Иванов Иван\n\n"
                    "Обязательно укажите имя приглашённого, чтобы всем было понятно, "
                    "кого добавили.\n\n"
                    "Проверить текущий состав и статистику можно командой:\n"
                    "/status",
                )
            except Exception as error:
                self.logger.warning("Не удалось отправить инструкцию к опросу: %s", error)
            date_text = datetime.strptime(target_date, "%Y-%m-%d").strftime("%d.%m.%Y")
            await self._notify_admins(
                f'📋 Я запустил опрос "{date_text}".\n\nЯ буду сообщать Вам о его результатах.'
            )
            return True

    async def handle_vote_event(self, event: dict) -> None:
        obj = event.get("object", {})
        user_id = int(obj.get("user_id", 0))
        peer_id = int(obj.get("peer_id", 0))
        event_id = str(obj.get("event_id", ""))
        payload = decode_payload(obj.get("payload"))
        command = payload.get("command")
        if command not in {"vote", "toggle_roster"}:
            return
        answer = "Не удалось принять голос"
        async with self.lock:
            poll = self.poll
            external = peer_id != self.settings.peer_id
            if user_id <= 0 or peer_id <= 0 or poll is None:
                answer = "Это не активный опрос"
            elif external and (
                command != "vote" or payload.get("poll_id") != poll["poll_id"]
            ):
                answer = "Откройте актуальную ссылку на голосование"
            elif not poll.get("is_open"):
                answer = "Голосование уже закрыто"
            elif (payload.get("poll_date") != poll.get("poll_date")
                  or ("poll_id" in payload and payload["poll_id"] != poll["poll_id"])):
                answer = "Этот опрос уже неактуален"
            elif command == "toggle_roster":
                poll["show_roster"] = not bool(poll.get("show_roster"))
                self.save()
                await self._refresh_poll_message(poll)
                answer = "Состав показан" if poll["show_roster"] else "Состав скрыт"
            elif payload.get("choice") not in {"yes", "no", "cancel"}:
                answer = "Неизвестный вариант ответа"
            else:
                choice = payload["choice"]
                if not external and not poll.get("conversation_message_id"):
                    poll["conversation_message_id"] = int(obj.get("conversation_message_id", 0))
                answer = await self._record_vote(poll, user_id, choice, external)
        if event_id and user_id and peer_id:
            try:
                await self.api.answer_event(event_id, user_id, peer_id, answer)
            except Exception as error:
                self.logger.warning("Не удалось показать ответ на кнопку: %s", error)

    async def _record_vote(self, poll: dict, user_id: int, choice: str, external: bool) -> str:
        """Apply both chat and Mini App votes while holding self.lock."""
        name = await self.api.user_name(user_id)
        try:
            if await self._link_poll_guests([name]):
                await self.refresh_teams("Приглашённый связан с аккаунтом участника.")
                await self._refresh_poll_message(poll)
        except Exception as error:
            self.logger.warning("Не удалось связать запись user_id=%s: %s", user_id, error)
        previous = poll.setdefault("voters", {}).get(str(user_id))
        if choice == "cancel":
            removed = remove_vote(poll, user_id)
            if removed is None:
                answer = "У вас пока нет голоса"
            else:
                self.save()
                if removed.get("choice") == "yes":
                    await self.refresh_teams(f"{name} отменил «ДА» и больше не в составе.")
                await self._send_threshold_events(poll)
                self.save()
                await self._refresh_poll_message(poll)
                answer = "Голос отменён. Теперь можно проголосовать заново"
        elif previous is not None:
            labels = {"yes": "ДА", "no": "Нет"}
            answer = (
                f"Ваш голос уже учтён: {labels[previous['choice']]}. "
                "Для изменения сначала нажмите «Отменить голос»"
            )
        else:
            if external and choice == "yes":
                # An invited player can be rated by the organizer by VK ID.
                self.state["players"].setdefault(str(user_id), {"name": name})
            set_vote(poll, user_id, name, choice)
            self.save()
            if choice == "yes":
                await self.refresh_teams(f"{name} добавился в состав.")
            await self._send_threshold_events(poll)
            self.save()
            await self._refresh_poll_message(poll)
            labels = {"yes": "ДА", "no": "Нет"}
            answer = f"Ваш голос: {labels[choice]}. Для изменения нажмите «Отменить голос»"
        return answer

    async def mini_vote(self, key: str, user_id: int, peer: int, action=None) -> dict:
        if type(user_id) is not int or user_id <= 0 or peer != self.settings.peer_id:
            raise ValueError
        async with self.lock:
            poll = self.poll
            if (not poll or not poll.get("is_open") or poll.get("peer_id") != peer
                    or vote_key(poll["poll_id"]) != key):
                return {"closed": True}

            def current():
                return poll["voters"].get(str(user_id), {}).get("choice")

            conflict = False
            if action is not None:
                if not isinstance(action, dict) or set(action) != {"choice", "expected"}:
                    raise ValueError
                choice = action["choice"]
                if choice not in ("yes", "no", "cancel"):
                    raise ValueError
                if (current() != action["expected"]
                        or (choice == "cancel") != (current() is not None)):
                    conflict = True
                else:
                    await self._record_vote(poll, user_id, choice, external=True)
            return {"date": poll["poll_date"], "question": poll["question"],
                    "total": counts(poll).total_yes, "choice": current(), "conflict": conflict}

    async def handle_outgoing_message(self, event: dict) -> None:
        obj = event.get("object", {})
        message = obj.get("message", obj)
        distribution = self.state.get("team_distribution")
        if distribution and int(message.get("peer_id", 0)) == self.settings.peer_id and (
            (distribution.get("random_id") and
             int(message.get("random_id", 0)) == distribution["random_id"])
            or (not message.get("random_id") and not distribution.get("message_id")
                and not distribution.get("conversation_message_id")
                and str(message.get("text", "")) == distribution["text"])
        ):
            async with self.lock:
                distribution["message_id"] = int(message.get("id", 0))
                distribution["conversation_message_id"] = int(
                    message.get("conversation_message_id", 0)
                )
                self.save()
                if distribution.get("invalidated"):
                    await self.refresh_teams(
                        distribution["reason"], force=True, rebuild=distribution["rebuild"],
                    )
            return
        poll = self.poll
        if not poll:
            return
        random_matches = int(message.get("random_id", 0)) == int(poll.get("random_id", 0))
        text_matches = str(message.get("text", "")) == self.render_poll(poll)
        if not (random_matches or text_matches):
            return
        poll["message_id"] = int(message.get("id", 0))
        poll["conversation_message_id"] = int(message.get("conversation_message_id", 0))
        self.save()
        await self._replace_pinned_message(
            message_id=int(poll.get("message_id", 0)),
            conversation_message_id=int(poll.get("conversation_message_id", 0)),
        )

    async def add_guest(self, label: str, user_id: int, user_name: str) -> None:
        async with self.lock:
            poll = self.poll
            if not poll or not poll.get("is_open"):
                await self._send(self.settings.peer_id, "Сейчас нет открытого опроса.")
                return
            add_manual_vote(poll, label, user_id, user_name, self.now())
            self.save()
            await self.refresh_teams(f"Добавлен приглашённый: {label}.")
            await self._send_threshold_events(poll)
            self.save()
            await self._refresh_poll_message(poll)
            await self._send(
                self.settings.peer_id,
                f"Добавлен: {label}\n{format_status(poll, self.settings.yes_threshold)}",
            )

    async def remove_guest(self, query: str) -> None:
        async with self.lock:
            poll = self.poll
            if not poll or not poll.get("is_open"):
                await self._send(self.settings.peer_id, "Сейчас нет открытого опроса.")
                return
            removed = remove_manual_vote(poll, query)
            if removed is None:
                await self._send(self.settings.peer_id, "Подходящий виртуальный голос не найден.")
                return
            self.save()
            await self.refresh_teams(f"Удалён приглашённый: {removed['label']}.")
            await self._send_threshold_events(poll)
            self.save()
            await self._refresh_poll_message(poll)
            await self._send(
                self.settings.peer_id,
                f"Убран: {removed['label']}\n{format_status(poll, self.settings.yes_threshold)}",
            )

    async def _archive_closed_poll(self, poll: dict) -> bool:
        if not poll_counts_for_attendance(self.state, poll):
            poll["is_open"] = False
            self._remember_final_teams(poll)
            self.save()
            return True
        try:
            members = await self.api.conversation_members(int(poll["peer_id"]))
        except Exception as error:
            self.logger.warning("Не удалось получить участников при закрытии: %s", error)
            await self._send(
                self.settings.peer_id,
                "Не удалось получить список участников беседы. Опрос пока открыт, "
                "статистика не изменена. Повторите /close.",
            )
            return False
        poll["is_open"] = False
        record_closed_poll(self.state, poll, members)
        self._remember_final_teams(poll)
        self.save()
        return True

    def _remember_final_teams(self, poll: dict) -> None:
        distribution = self.state.get("team_distribution")
        if not distribution or distribution.get("snapshot") != self.team_snapshot(poll):
            return
        teams = distribution_teams(distribution)
        if not teams:
            return
        expected = {p["id"] for p in poll_players(poll, self.state["players"])
                    if p["position"] == "field"}
        if not valid_teams(teams, expected):
            return
        history = self.state["team_history"]
        if any(entry["poll_id"] == poll["poll_id"] for entry in history):
            return
        history.append({"poll_id": poll["poll_id"], "poll_date": poll["poll_date"],
                        "teams": deepcopy(teams)})
        del history[:-HISTORY_LIMIT]

    def _create_tournament(self, poll: dict) -> str | None:
        directory = getattr(self.settings, "tournament_dir", None)
        archive = self.state["attendance"]["polls"].get(poll["poll_id"])
        distribution = self.state.get("team_distribution")
        if not directory or not archive or not distribution:
            return None
        if distribution.get("snapshot") != self.team_snapshot(poll):
            return None
        teams = distribution_teams(distribution)
        if not teams or len(teams) != 3:
            return None
        return create_tournament(directory, poll, distribution, teams, archive, self.settings)

    async def _send_poll_result(self, poll: dict) -> None:
        peer = self.settings.peer_id
        text = f"Голосование закрыто.\n{format_status(poll, self.settings.yes_threshold)}"
        try:
            key = self._create_tournament(poll)
        except (OSError, ValueError, KeyError) as error:
            self.logger.error("Не удалось создать турнир: %s", error)
            await self._notify_admins("Опрос закрыт, но не удалось сохранить составы турнира.")
            key = None
        if key:
            try:
                await self.api.send_message(peer, text, tournament_keyboard(key))
                return
            except VkApiError as error:
                if error.code not in (100, 911, 912):
                    raise
                self.logger.warning("VK отклонил кнопку турнира: %s", error.code)
                text += f"\n🏆 Открыть турнир: https://vk.com/app{APP_ID}#cup={key}"
        await self._send(peer, text)

    async def close_poll(self) -> None:
        async with self.lock:
            poll = self.poll
            if not poll or not poll.get("is_open"):
                return
            if not await self._archive_closed_poll(poll):
                return
            try:
                await self._refresh_poll_message(poll)
            except Exception as error:
                self.logger.warning("Не удалось обновить закрытый опрос: %s", error)
            try:
                await self.api.unpin_message(self.settings.peer_id)
            except Exception as error:
                self.logger.warning("Не удалось открепить закрытый опрос: %s", error)
            try:
                await self._send_poll_result(poll)
            except Exception as error:
                self.logger.warning("Не удалось отправить итог закрытого опроса: %s", error)
            self.state["current_poll"] = None
            self.save()

    async def check_deadline(self) -> None:
        poll = self.poll
        today = self.now().strftime("%Y-%m-%d")
        if (
            not poll
            or poll.get("poll_date") != today
            or not poll.get("is_open")
            or poll.get("notified_deadline")
        ):
            return
        poll["notified_deadline"] = True
        self.save()
        total = counts(poll).total_yes
        if total < self.settings.yes_threshold:
            deadline_time = (
                f"{self.schedule['deadline_hour']:02d}:{self.schedule['deadline_minute']:02d}"
            )
            await self._notify_admins(
                f"⚠️ {deadline_time} — в опросе только {total} «ДА» "
                f"из {self.settings.yes_threshold} нужных."
            )

    async def remind_game(self, reminder_key: str) -> None:
        poll = self.poll
        today = self.now().strftime("%Y-%m-%d")
        if (
            not poll
            or poll.get("poll_date") != today
            or reminder_key in poll.get("sent_reminders", [])
            or counts(poll).total_yes < self.settings.yes_threshold
        ):
            return
        await self._send(
            self.settings.peer_id,
            "Мужчины, напоминаю что сегодня вы играете. Всем приятной игры и без травм 🏃",
        )
        poll.setdefault("sent_reminders", []).append(reminder_key)
        self.save()

    def schedule_text(self) -> str:
        s = self.schedule
        return (
            f"Опрос: {s['poll_days']} {s['poll_hour']:02d}:{s['poll_minute']:02d}\n"
            f"Дедлайн: {s['deadline_days']} {s['deadline_hour']:02d}:{s['deadline_minute']:02d}\n"
            f"Закрытие: {s['close_days']} {s['close_hour']:02d}:{s['close_minute']:02d}\n"
            f"Напоминание пн: {s['remind_mon_days']} "
            f"{s['remind_mon_hour']:02d}:{s['remind_mon_minute']:02d}\n"
            f"Напоминание чт: {s['remind_thu_days']} "
            f"{s['remind_thu_hour']:02d}:{s['remind_thu_minute']:02d}"
        )

    async def _reschedule(self) -> None:
        if self.reschedule_callback is None:
            return
        result = self.reschedule_callback()
        if inspect.isawaitable(result):
            await result

    async def set_time(self, args: list[str]) -> str:
        if not args:
            return self.schedule_text()
        if len(args) != 2 or args[0] not in TIME_KEYS:
            return "Формат: /settime poll|deadline|close|remind_mon|remind_thu ЧЧ:ММ"
        try:
            hour_text, minute_text = args[1].split(":", 1)
            hour, minute = int(hour_text), int(minute_text)
        except ValueError:
            return "Время должно быть в формате ЧЧ:ММ"
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            return "Недопустимое время"
        hour_key, minute_key, label = TIME_KEYS[args[0]]
        self.schedule[hour_key], self.schedule[minute_key] = hour, minute
        self.save()
        await self._reschedule()
        return f"Изменено: {label} — {hour:02d}:{minute:02d}"

    async def set_days(self, args: list[str]) -> str:
        if not args:
            return self.schedule_text()
        if len(args) != 2 or args[0] not in DAY_KEYS:
            return "Формат: /setdays poll|deadline|close|remind_mon|remind_thu mon,thu"
        days = [day.strip().lower() for day in args[1].split(",")]
        if not days or any(day not in VALID_DAYS for day in days):
            return "Допустимые дни: mon,tue,wed,thu,fri,sat,sun"
        self.schedule[DAY_KEYS[args[0]]] = ",".join(days)
        self.save()
        await self._reschedule()
        return f"Дни изменены: {args[0]} — {','.join(days)}"

    async def player_command(
        self, command: str, args: list[str], peer_id: int, *, raise_api_errors: bool = False
    ) -> None:
        try:
            if command == "/players" and args == ["sync"]:
                members = await self.api.conversation_members(self.settings.peer_id)
                async with self.lock:
                    players = self.state["players"]
                    link_guest_players(players, members)
                    for key, name in members.items():
                        players.setdefault(key, {"rating": None})["name"] = name
                    self.save()
                    await self.refresh_teams("Обновлены имена игроков в справочнике.")
                    await self._refresh_poll_message()
                await self._send(peer_id, f"Обновлено участников беседы: {len(members)}.")
            elif command == "/players" and args:
                raise ValueError("Формат: /players или /players sync")
            elif command == "/alias":
                query, separator, alias = " ".join(args).partition("|")
                if not separator or not query.strip() or not alias.strip():
                    raise ValueError("Формат: /alias VK_ID или ФИО | дополнительное имя")
                async with self.lock:
                    key = add_alias(self.state["players"], query.strip(), alias.strip())
                    self.save()
                    await self.refresh_teams(
                        "Владелец рейтингов обновил дополнительные имена игроков."
                    )
                await self._send(
                    peer_id,
                    f"Имя «{alias.strip()}» привязано к {self.state['players'][key]['name']}",
                )
                return
            elif command in {"/rating", "/position"}:
                if len(args) < 2:
                    example = "2" if self.state.get("rating_order") == "lower" else "7"
                    raise ValueError(
                        f"Формат: /rating ФИО {example} или /position ФИО полевой|вратарь"
                    )
                if command == "/rating":
                    rating = parse_rating(args[-1])
                    if self.state.get("rating_order") == "lower" and rating > 4:
                        raise ValueError("Рейтинг от 1 до 4: 1 — сильнейшие, 4 — слабейшие")
                else:
                    position = {"полевой": "field", "вратарь": "goalkeeper"}.get(args[-1].lower())
                    if position is None:
                        raise ValueError("Роль: полевой или вратарь")
                query = " ".join(args[:-1])
                members = await self.api.conversation_members(self.settings.peer_id)
                async with self.lock:
                    players = deepcopy(self.state["players"])
                    link_guest_players(players, members)
                    try:
                        key = find_player(players, query)
                    except ValueError:
                        # Named guests may be registered without a VK account.
                        if (query.isdigit() and query not in members) or any(
                            any(name_key(name) == name_key(query)
                                for name in [p["name"], *p.get("aliases", [])])
                            for p in players.values()
                        ):
                            raise
                        matches = [member_id for member_id, name in members.items()
                                   if member_id == query or name_key(name) == name_key(query)]
                        if len(matches) > 1:
                            raise ValueError("Есть тёзки. Укажите VK ID.")
                        if matches:
                            key = matches[0]
                            players.setdefault(key, {"name": members[key]})
                        else:
                            key = "guest:" + name_key(query)
                            players[key] = {"name": query}
                    if key.startswith("guest:") and any(
                        key in matching_guests(players, name) for name in members.values()
                    ):
                        raise ValueError(
                            "Не удалось однозначно связать гостя с участником беседы. "
                            "Укажите VK ID участника вместо ФИО."
                        )
                    player = players[key]
                    if command == "/rating":
                        if player.get("position") == "goalkeeper":
                            player["keeper_rating"] = rating
                        else:
                            player["position"] = "field"
                            player["rating"] = rating
                    elif position != player.get("position"):
                        player["position"] = position
                        if position == "goalkeeper":
                            if player.get("rating") is not None:
                                player["field_rating"] = player["rating"]
                            player["rating"] = None
                        else:
                            player["rating"] = player.pop("field_rating", player.get("rating"))
                    self.state["players"] = players
                    self.save()
                    reason = (
                        f"Владелец рейтингов изменил рейтинг игрока {players[key]['name']}."
                        if command == "/rating" else
                        f"Владелец рейтингов изменил роль игрока {players[key]['name']}."
                    )
                    await self.refresh_teams(reason)
                    await self._refresh_poll_message()
                value = format_rating(rating) if command == "/rating" else args[-1].lower()
                await self._send(peer_id, f"Сохранено: {players[key]['name']} — {value}")
                return
            lines = ["⚽ РЕЙТИНГ ИГРОКОВ", "", "Рейтинг │ ФИО", "────────────────────"]
            if self.state.get("rating_order") == "lower":
                lines.insert(1, "1 — сильнейшие · 4 — слабейшие")
            for player in sorted(
                self.state["players"].values(),
                key=lambda p: (
                    p.get("position") == "goalkeeper",
                    p.get("rating") is None,
                    (p.get("rating") or 0) * (
                        1 if self.state.get("rating_order") == "lower" else -1
                    ),
                    name_key(p["name"]),
                ),
            ):
                lines.append(player_row(player))
            chunk = ""
            for line in lines:
                if len(chunk) + len(line) > 3500:
                    await self._send(peer_id, chunk.rstrip())
                    chunk = ""
                chunk += line + "\n"
            await self._send(peer_id, chunk.rstrip())
        except (ValueError, VkApiError) as error:
            if raise_api_errors and isinstance(error, VkApiError):
                raise
            await self._send(peer_id, f"Не удалось: {error}")

    async def send_shared_poll(self, user_id: int, poll_id: str) -> None:
        async with self.lock:
            poll = self.poll
            if not poll or not poll.get("is_open") or poll["poll_id"] != poll_id:
                await self._send(user_id, "Этот опрос уже закрыт или неактуален.")
                return
            choice = poll.get("voters", {}).get(str(user_id), {}).get("choice")
            label = {"yes": "Иду", "no": "Не иду"}.get(choice, "Нет голоса")
            await self.api.send_message(
                user_id,
                f"⚽ {poll['question']}\n📅 {poll['poll_date']}\nВаш голос: {label}",
                poll_keyboard(poll["poll_date"], poll_id=poll_id, include_roster=False),
            )

    async def handle_message_event(self, event: dict) -> None:
        message = event.get("object", {}).get("message", {})
        peer_id = int(message.get("peer_id", 0))
        user_id = int(message.get("from_id", 0))
        text = str(message.get("text", "")).strip()
        action = message.get("action") or {}
        if peer_id == self.settings.peer_id and action.get("type") in {
            "chat_invite_user", "chat_invite_user_by_link",
        }:
            members = await self.api.conversation_members(peer_id)
            async with self.lock:
                if link_guest_players(self.state["players"], members):
                    self.save()
                    await self.refresh_teams("Приглашённый вступил в беседу.")
                    await self._refresh_poll_message()
            return
        if user_id <= 0 or not text:
            return
        command_text = text.split("@", 1)[0] if text.startswith("/") else text
        parts = command_text.split()
        command = parts[0].lower() if parts else ""
        args = parts[1:]
        if peer_id == user_id and command == "/vote":
            if len(args) != 1:
                await self._send(peer_id, "Откройте ссылку из пересланного опроса.")
            else:
                await self.send_shared_poll(user_id, args[0])
            return
        ref = str(message.get("ref") or "")
        if (peer_id == user_id and ref.startswith("vote_")
                and (not command.startswith("/") or command == "/start")):
            await self.send_shared_poll(user_id, ref[5:])
            return
        if command == "/where":
            await self._send(peer_id, f"peer_id={peer_id}\nuser_id={user_id}")
            return
        if command == "/repair":
            if peer_id not in {user_id, self.settings.peer_id}:
                return
            if not self.is_admin(user_id):
                await self._send(peer_id, "Восстанавливать кнопки может только администратор.")
                return
            await self.repair_poll_buttons(peer_id)
            return
        if user_id in self.pending_announcements and command != "/cancel":
            self.pending_announcements.remove(user_id)
            await self._send(self.settings.peer_id, text)
            await self._send(peer_id, "Объявление опубликовано.")
            return
        if command == "/cancel" and self.is_admin(user_id):
            self.pending_announcements.discard(user_id)
            await self._send(peer_id, "Ввод объявления отменён.")
            return
        if command in {"/players", "/rating", "/position", "/alias"}:
            if peer_id not in {user_id, self.settings.peer_id}:
                return
            if command == "/players" and not args and peer_id == self.settings.peer_id:
                try:
                    await self.player_command(command, args, user_id, raise_api_errors=True)
                except VkApiError as error:
                    self.logger.warning(
                        "Не удалось отправить рейтинг user_id=%s: %s", user_id, error
                    )
                    if error.code in {900, 901, 902}:
                        await self._send(
                            peer_id,
                            "Не удалось отправить рейтинг в личку. Откройте сообщения бота: "
                            f"https://vk.me/club{self.settings.group_id} "
                            "— разрешите сообщения и напишите /players.",
                        )
                    else:
                        await self._send(peer_id, "Не удалось отправить рейтинг. Попробуйте позже.")
                else:
                    await self._send(peer_id, "Рейтинг отправлен в личные сообщения.")
                return
            if (command == "/players" and not args) or self.can_edit_ratings(user_id):
                await self.player_command(command, args, peer_id)
            else:
                await self._send(
                    peer_id, "Изменять игроков и рейтинги может только владелец рейтинга."
                )
            return
        if command == "/stats" and (
            peer_id == self.settings.peer_id or (peer_id == user_id and self.is_admin(user_id))
        ):
            limit = None
            if args:
                try:
                    if len(args) != 1:
                        raise ValueError
                    limit = int(args[0])
                    if limit <= 0:
                        raise ValueError
                except ValueError:
                    await self._send(
                        peer_id, "Формат: /stats — все игроки; /stats 10 — топ-10. "
                        "Укажите целое число больше нуля.",
                    )
                    return
            result = statistics_text(self.state, limit=limit)
            chunk = ""
            for line in result.splitlines():
                if len(chunk) + len(line) > 3500:
                    await self._send(peer_id, chunk.rstrip())
                    chunk = ""
                chunk += line + "\n"
            await self._send(peer_id, chunk.rstrip())
            return
        if peer_id != self.settings.peer_id:
            if command in {"/start", "/help"} and self.is_admin(user_id):
                await self._send(
                    peer_id,
                    "Личные уведомления администратора включены. "
                    "Сюда будут приходить сообщения о запуске опроса и дедлайне.",
                )
                return
            if command == "/announce" and self.is_admin(user_id):
                self.pending_announcements.add(user_id)
                await self._send(peer_id, "Пришлите следующим сообщением текст объявления.")
            return
        if command in {"/start", "/help"}:
            await self._send(
                peer_id,
                "Команды: /poll, /status, /close, /plus1, /minus1, /settime, /setdays, /where, "
                "/teams (админ), /repair (админ), /stats [число]. "
                "Рейтинги в беседе или личке: /players; "
                "только для владельца рейтингов: /players sync, /rating, "
                "/position, /alias",
            )
            return
        if command == "/status":
            if self.poll is None:
                await self._send(peer_id, "Активного опроса нет.")
            else:
                await self._send(
                    peer_id,
                    format_status(
                        self.poll, self.settings.yes_threshold, detailed=True,
                        players=self.state["players"],
                    ),
                )
            return
        if command == "/teams" and self.is_admin(user_id):
            async with self.lock:
                if args and args[0].lower() == "rebuild" and (
                    not self.poll or not self.poll.get("is_open")
                ):
                    await self._send(
                        peer_id,
                        "Опрос закрыт или активного опроса нет. "
                        "Пересборка недоступна; опубликованные составы сохранены.",
                    )
                    return
                await self._link_poll_guests()
                if self.poll is None:
                    await self._send(peer_id, "Активного опроса нет.")
                else:
                    distribution = self.state.get("team_distribution")
                    if distribution:
                        if args and args[0].lower() == "rebuild":
                            await self.refresh_teams(
                                "Администратор запросил пересборку команд.", force=True,
                            )
                            return
                        if not distribution.get("invalidated") and (
                            self.team_snapshot(self.poll) == distribution["snapshot"]
                        ):
                            await self._send(
                                peer_id, "Команды уже распределены. Составы актуальны."
                            )
                        else:
                            await self.refresh_teams("Состав или рейтинги изменились.")
                        return
                    try:
                        result, teams = self.prepare_teams(self.poll)
                    except ValueError as error:
                        result = str(error)
                    if result.startswith("⚽ КОМАНДА"):
                        await self.publish_teams(self.poll, result, teams)
                    else:
                        await self._send(peer_id, result)
            return
        if command == "/poll" and self.is_admin(user_id):
            created = await self.create_poll(force=False)
            if not created:
                await self._refresh_poll_message()
            return
        if command == "/close" and self.is_admin(user_id):
            await self.close_poll()
            return
        if command == "/announce" and self.is_admin(user_id):
            self.pending_announcements.add(user_id)
            await self._send(peer_id, "Пришлите следующим сообщением текст объявления.")
            return
        if command == "/settime" and self.is_admin(user_id):
            await self._send(peer_id, await self.set_time(args))
            return
        if command == "/setdays" and self.is_admin(user_id):
            await self._send(peer_id, await self.set_days(args))
            return
        user_name = await self.api.user_name(user_id)
        if command == "/plus1" and self.is_admin(user_id):
            await self.add_guest(" ".join(args) or f"Гость от {user_name}", user_id, user_name)
            return
        if command in {"/minus1", "-1"} and self.is_admin(user_id):
            await self.remove_guest(" ".join(args))
            return
        guest_name = parse_plus_one(text, user_name)
        if guest_name is not None:
            await self.add_guest(guest_name, user_id, user_name)

    async def handle_update(self, event: dict) -> None:
        event_type = event.get("type")
        try:
            if event_type == "message_event":
                await self.handle_vote_event(event)
            elif event_type == "message_new":
                await self.handle_message_event(event)
            elif event_type == "message_reply":
                await self.handle_outgoing_message(event)
        except VkApiError as error:
            self.logger.error("Ошибка VK API при обработке события: %s", error)
        except Exception:
            self.logger.exception("Ошибка при обработке VK event=%r", event)
