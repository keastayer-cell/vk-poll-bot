from __future__ import annotations

from fractions import Fraction
from functools import lru_cache
from itertools import combinations
from math import lcm

from .ratings import format_rating, rating_units, valid_rating
from .team_selection import TeamSelection
from .text_tables import player_row

TEAM_KITS = ("⬛ Форма: чёрная", "⬜ Форма: белая", "🟥 Форма: красная")


def name_key(name: str) -> str:
    return " ".join(sorted(name.casefold().replace("ё", "е").split()))


def find_player(players: dict, query: str) -> str:
    if query in players:
        return query
    matches = [key for key, p in players.items()
               if any(name_key(name) == name_key(query)
                      for name in [p["name"], *p.get("aliases", [])])]
    if len(matches) > 1:
        raise ValueError("Есть тёзки. Укажите VK ID из /players.")
    if not matches:
        raise ValueError(f"Не найден игрок: {query}")
    return matches[0]


def matching_guests(players: dict, name: str) -> list[str]:
    """Only full, explicitly stored names may identify a guest automatically."""
    normalized = name_key(name)
    if len(normalized.split()) < 2:
        return []
    return [key for key, player in players.items() if key.startswith("guest:") and any(
        name_key(value) == normalized
        for value in [player["name"], *player.get("aliases", [])]
    )]


def link_guest_players(players: dict, members: dict[str, str]) -> list[str]:
    """Move unambiguous guest identities to verified conversation members' VK IDs."""
    linked = []
    members = {key: name for key, name in members.items() if key.isdigit() and int(key) > 0}
    for user_id, name in members.items():
        guests = matching_guests(players, name)
        if len(guests) != 1:
            continue
        guest = players[guests[0]]
        full_names = {name_key(value) for value in [guest["name"], *guest.get("aliases", [])]
                      if len(name_key(value).split()) >= 2}
        if sum(name_key(value) in full_names for value in members.values()) != 1:
            continue
        if any(key.isdigit() and key != user_id and any(
            name_key(value) in full_names
            for value in [player["name"], *player.get("aliases", [])]
        ) for key, player in players.items()):
            continue
        existing = players.get(user_id, {})
        if (existing.get("position") and guest.get("position")
                and existing["position"] != guest["position"]):
            continue
        rating_keys = ("rating", "field_rating", "keeper_rating")
        if any(existing.get(key) is not None and guest.get(key) is not None
               and existing[key] != guest[key] for key in rating_keys):
            continue
        merged = {**guest, **existing, "name": name}
        for key in rating_keys:
            if existing.get(key) is None and key in guest:
                merged[key] = guest[key]
        merged.setdefault("rating", None)
        if not existing.get("position") and guest.get("position"):
            merged["position"] = guest["position"]
        aliases = [*guest.get("aliases", []), guest["name"],
                   *existing.get("aliases", [])]
        if existing.get("name"):
            aliases.append(existing["name"])
        merged["aliases"] = list(dict.fromkeys(alias for alias in aliases if alias != name))
        players[user_id] = merged
        del players[guests[0]]
        linked.append(user_id)
    return linked


def add_alias(players: dict, query: str, alias: str) -> str:
    key = find_player(players, query)
    alias = " ".join(alias.split())
    if not alias:
        raise ValueError("Укажите дополнительное имя")
    for other_key, player in players.items():
        if other_key != key and (
            alias == other_key or any(name_key(name) == name_key(alias)
                                     for name in [player["name"], *player.get("aliases", [])])
        ):
            raise ValueError("Это имя уже относится к другому игроку. Используйте ФИО или VK ID.")
    player = players[key]
    if not any(name_key(name) == name_key(alias)
               for name in [player["name"], *player.get("aliases", [])]):
        player.setdefault("aliases", []).append(alias)
    return key


def poll_players(poll: dict, players: dict) -> list[dict]:
    result = []
    seen = set()
    entries = [(key, v["name"]) for key, v in poll.get("voters", {}).items()
               if v.get("choice") == "yes"]
    entries += [(None, v["label"]) for v in poll.get("manual_yes_voters", {}).values()]
    for key, name in entries:
        if key is None:
            key = find_player(players, name)
        player = players.get(key, {})
        position = player.get("position")
        if position not in {"field", "goalkeeper"}:
            raise ValueError(f"Не задана роль: {name}. Админ: /position {key} полевой|вратарь")
        rating = player.get("rating")
        if position == "field" and not valid_rating(rating):
            raise ValueError(f"Не заполнен рейтинг: {name}. Админ: /rating {key} 1–10")
        if key in seen:
            raise ValueError(f"Игрок записан дважды: {name}. Уберите лишний +1.")
        seen.add(key)
        result.append({"id": key, "name": player.get("name", name), "rating": rating,
                       "position": position})
    keepers = [player for player in result if player["position"] == "goalkeeper"]
    if len(keepers) == 1:
        keeper = keepers[0]
        keeper["rating"] = players[keeper["id"]].get("keeper_rating")
    return result


class TeamRules:
    def __init__(self, pair: tuple[str, ...], keeper: dict | None):
        self.pair = frozenset(pair)
        self.keeper = keeper
        self.keeper_units = (
            rating_units(keeper["rating"]) if keeper and keeper["rating"] is not None else None
        )

    def allows(self, groups, players):
        return all(not self.pair <= {players[i]["id"] for i in group} for group in groups)

    def keeper_plan(self, teams, sums):
        allowed = [
            i for i, team in enumerate(teams)
            if not self.pair or not self.pair <= {*team, self.keeper["id"]}
        ]
        if self.keeper_units is None:
            return 0, allowed[0]

        def spread(index):
            averages = [
                Fraction(total + self.keeper_units, len(team) + 1) if i == index
                else Fraction(total, len(team))
                for i, (team, total) in enumerate(zip(teams, sums))
            ]
            return max(averages) - min(averages)

        return min((spread(i), i) for i in allowed)


def choose_groups(candidates, players, field_score, selection, rules):
    if not candidates:
        raise ValueError("Невозможно распределить игроков из заданной пары по разным командам.")
    score = field_score
    if rules and rules.keeper_units is not None:
        units = [rating_units(player["rating"]) for player in players]

        @lru_cache(maxsize=None)
        def team(group):
            return [players[i]["id"] for i in group], sum(units[i] for i in group)

        def score(candidate):
            ids, sums = zip(*(team(group) for group in candidate[-1]))
            spread, _ = rules.keeper_plan(ids, sums)
            return spread, *field_score(candidate)

    return (selection.select(candidates, players, score) if selection
            else min(candidates, key=score)[-1])


def balanced_teams(
    players: list[dict], team_size: int = 5, *, selection: TeamSelection | None = None,
    rules: TeamRules | None = None,
) -> list[list[dict]]:
    if team_size not in {4, 5, 6} or len(players) not in {2 * team_size, 3 * team_size}:
        raise ValueError("Нужны две или три равные команды.")
    candidates = []
    minimum_spread = None
    indices = tuple(range(len(players)))
    units = tuple(rating_units(p["rating"]) for p in players)
    # Fix the first player in each group to avoid permutations of identical partitions.
    for tail in combinations(indices[1:], team_size - 1):
        first = (0,) + tail
        remaining = tuple(i for i in indices if i not in first)
        second_choices = (
            [remaining] if len(remaining) == team_size else
            [(remaining[0],) + c for c in combinations(remaining[1:], team_size - 1)]
        )
        for second in second_choices:
            third = tuple(i for i in remaining if i not in second)
            groups = [first, second] + ([third] if third else [])
            if rules and rules.pair and not rules.allows(groups, players):
                continue
            totals = [sum(units[i] for i in group) for group in groups]
            spread = max(totals) - min(totals)
            if minimum_spread is None or spread < minimum_spread:
                minimum_spread = spread
                candidates = [candidate for candidate in candidates
                              if candidate[0] <= minimum_spread + 20]
            if spread > minimum_spread + 20:
                continue
            profiles = [sorted((units[i] for i in group), reverse=True)
                        for group in groups]
            # Compare strongest with strongest, second with second, etc. This penalizes
            # concentration of stars/weak players even when the totals happen to match.
            profile_cost = sum(
                (profiles[a][rank] - profiles[b][rank]) ** 2
                for a in range(len(groups)) for b in range(a + 1, len(groups))
                for rank in range(team_size)
            )
            candidates.append((spread, profile_cost, sum(t * t for t in totals), groups))
    def score(candidate):
        return candidate[1], candidate[0], candidate[2]

    best_groups = choose_groups(candidates, players, score, selection, rules)
    return [[players[i] for i in group] for group in best_groups]


def balanced_three_with_substitutes(
    players: list[dict], *, selection: TeamSelection | None = None,
    rules: TeamRules | None = None,
) -> list[list[dict]]:
    if len(players) not in {13, 14}:
        raise ValueError("Для трёх неравных составов нужны 13 или 14 полевых")
    indices = tuple(range(len(players)))
    units = tuple(rating_units(p["rating"]) for p in players)
    candidates = []
    minimum_spread = None

    @lru_cache(maxsize=None)
    def metrics(group):
        ratings = sorted((units[i] for i in group), reverse=True)
        # Twenty quantiles compare all players in unequal-sized teams fairly.
        profile = tuple(r for r in ratings for _ in range(20 // len(group)))
        average_scaled = sum(ratings) * (20 // len(group))
        return average_scaled, profile

    for five in combinations(indices, 5):
        remaining = tuple(i for i in indices if i not in five)
        second_choices = (
            [(remaining[0],) + tail for tail in combinations(remaining[1:], 3)]
            if len(players) == 13 else combinations(remaining, 5)
        )
        for second in second_choices:
            # The two five-player squads are interchangeable.
            if len(players) == 14 and five[0] > second[0]:
                continue
            third = tuple(i for i in remaining if i not in second)
            groups = [five, second, third]
            if rules and rules.pair and not rules.allows(groups, players):
                continue
            values = [metrics(group) for group in groups]
            averages = [value[0] for value in values]
            # Every larger squad must also be at least as strong per player.
            if any(averages[a] < averages[b]
                   for a in range(3) for b in range(3)
                   if len(groups[a]) > len(groups[b])):
                continue
            spread = max(averages) - min(averages)
            if minimum_spread is None or spread < minimum_spread:
                minimum_spread = spread
                candidates = [c for c in candidates if c[0] <= minimum_spread + 100]
            # Same half-a-rating-point tolerance as two points per four-player side.
            if spread > minimum_spread + 100:
                continue
            profile_cost = sum(
                (values[a][1][rank] - values[b][1][rank]) ** 2
                for a in range(3) for b in range(a + 1, 3) for rank in range(20)
            )
            candidates.append((spread, profile_cost, sum(a * a for a in averages), groups))
    def score(candidate):
        return candidate[1], candidate[0], candidate[2]

    best_groups = choose_groups(candidates, players, score, selection, rules)
    return [[players[i] for i in group] for group in best_groups]


def balanced_with_substitutes(
    players: list[dict], *, selection: TeamSelection | None = None,
    rules: TeamRules | None = None,
) -> list[list[dict]]:
    """Balance two squads, with the larger squad at least as strong per player."""
    if not 8 <= len(players) <= 16:
        raise ValueError("Для двух составов нужны от 8 до 16 полевых")
    large_size = (len(players) + 1) // 2
    small_size = len(players) // 2
    scale = lcm(large_size, small_size)
    indices = tuple(range(len(players)))
    units = tuple(rating_units(p["rating"]) for p in players)
    candidates = []
    minimum_spread = None
    for large in combinations(indices, large_size):
        small = tuple(i for i in indices if i not in large)
        groups = [large, small]
        if rules and rules.pair and not rules.allows(groups, players):
            continue
        profiles = [tuple(r for r in sorted(
            (units[i] for i in group), reverse=True
        ) for _ in range(scale // len(group))) for group in groups]
        averages = [sum(profile) for profile in profiles]
        if averages[0] < averages[1]:
            continue
        spread = averages[0] - averages[1]
        if minimum_spread is None or spread < minimum_spread:
            minimum_spread = spread
            candidates = [c for c in candidates if c[0] <= minimum_spread + scale * 5]
        if spread > minimum_spread + scale * 5:
            continue
        profile_cost = sum((a - b) ** 2 for a, b in zip(*profiles))
        candidates.append((spread, profile_cost, groups))
    def score(candidate):
        return candidate[1], candidate[0]

    best_groups = choose_groups(candidates, players, score, selection, rules)
    return [[players[i] for i in group] for group in best_groups]


def teams_text(
    poll: dict, players: dict, *, lower_is_stronger: bool = False,
    selection: TeamSelection | None = None, separate_pair: tuple[str, ...] = (),
) -> str:
    total = sum(v.get("choice") == "yes" for v in poll.get("voters", {}).values())
    total += len(poll.get("manual_yes_voters", {}))
    if total < 10:
        return f"Записалось {total}. Для распределения нужны минимум 10 человек, включая вратарей."
    if not 10 <= total <= 16:
        return f"Записалось {total}. Пока поддерживаем от 10 до 16 записавшихся."
    roster = poll_players(poll, players)
    keepers = [p for p in roster if p["position"] == "goalkeeper"]
    fields = [p for p in roster if p["position"] == "field"]
    if len(fields) == 11 and len(keepers) == 3:
        return ("⚠️ Распределение невозможно: записались 11 полевых и 3 вратаря. "
                "Для трёх команд по 4 полевых не хватает одного полевого игрока.")
    if lower_is_stronger:
        for player in fields:
            if player["rating"] > 4:
                raise ValueError(
                    f"Обновите рейтинг по шкале 1–4: {player['name']}. "
                    "1 — сильнейшие, 4 — слабейшие."
                )
    original_ratings = {p["id"]: p["rating"] for p in fields}
    if lower_is_stronger:
        # Negation preserves exact differences and makes lower ratings stronger
        # for the existing sum, profile and unequal-team balancing rules.
        fields = [{**p, "rating": -p["rating"]} for p in fields]
    if not 8 <= len(fields) <= 16:
        return ("Нужны от 8 до 16 полевых. "
                f"Сейчас игроков: {total}, полевых: {len(fields)}, "
                f"вратарей: {len(keepers)}. Проверьте роли игроков.")
    pair = separate_pair if set(separate_pair) <= {p["id"] for p in roster} else ()
    keeper = keepers[0] if len(keepers) == 1 else None
    if keeper and keeper["rating"] is not None:
        if not valid_rating(keeper["rating"]) or (lower_is_stronger and keeper["rating"] > 4):
            raise ValueError(f"Проверьте рейтинг вратаря: {keeper['name']}.")
        keeper = {**keeper, "rating": -keeper["rating"] if lower_is_stronger else keeper["rating"]}
    elif keeper and keeper["id"] not in pair:
        keeper = None
    rules = TeamRules(pair, keeper) if pair or keeper else None
    six_a_side = len(fields) == 12 and len(keepers) < 2
    starters = 6 if six_a_side else 4
    if total == 16:
        teams = balanced_with_substitutes(fields, selection=selection, rules=rules)
    elif six_a_side:
        teams = balanced_teams(fields, team_size=6, selection=selection, rules=rules)
    elif len(fields) in {13, 14}:
        teams = balanced_three_with_substitutes(fields, selection=selection, rules=rules)
    elif len(fields) in {8, 12}:
        teams = balanced_teams(fields, team_size=4, selection=selection, rules=rules)
    elif len(fields) in {10, 15}:
        teams = balanced_teams(fields, team_size=5, selection=selection, rules=rules)
    else:
        teams = balanced_with_substitutes(fields, selection=selection, rules=rules)
    keeper_team = None
    if keeper:
        _, keeper_team = rules.keeper_plan(
            [[p["id"] for p in team] for team in teams],
            [sum(rating_units(p["rating"]) for p in team) for team in teams],
        )
    sections = []
    for number, team in enumerate(teams, 1):
        team = [{**p, "rating": original_ratings[p["id"]]} for p in team]
        ordered = sorted(team, key=lambda p: (
            p["rating"] if lower_is_stronger else -p["rating"], p["name"]
        ))
        total_rating = sum(p["rating"] for p in team)
        if total == 16:
            game_format = ""
            lineup = "\n".join(player_row(p) for p in ordered)
        else:
            game_format = f"На поле: {starters} · Замены: {len(team) - starters}\n"
            lineup = ("Основной состав\n" +
                      "\n".join(player_row(p) for p in ordered[:starters]) +
                      ("\n\nЗамены\n" + "\n".join(player_row(p) for p in ordered[starters:])
                       if len(ordered) > starters else ""))
        keeper_line = ""
        rated_count = len(team)
        if number - 1 == keeper_team:
            assigned = keepers[0]
            keeper_line = f"🧤 Вратарь: {assigned['name']}"
            if assigned["rating"] is not None:
                total_rating += assigned["rating"]
                rated_count += 1
                keeper_line += f" · рейтинг {format_rating(assigned['rating'])}"
            keeper_line += "\n"
        sections.append(
            f"⚽ КОМАНДА {number} · {len(team)} полевых\n{TEAM_KITS[number - 1]}\n" +
            keeper_line + game_format +
            f"Сумма {format_rating(total_rating)} · "
            f"Средний всего состава {total_rating / rated_count:.2f}".replace(".", ",") + "\n" +
            "Рейтинг │ ФИО\n────────────────────\n" + lineup
        )
    if keepers and keeper_team is None:
        sections.append("🧤 Вратари (распределите сами):\n" +
                        "\n".join(player_row(p) for p in keepers))
        if pair and any(p["id"] in pair for p in keepers):
            names = [p["name"] for p in roster if p["id"] in pair]
            sections.append(f"При назначении вратарей разведите по командам: {' и '.join(names)}.")
    elif not keepers:
        sections.append("🧤 Вратари не записались. Кто встанет в ворота — решите сами.")
    return "\n\n".join(sections)
