"""Reporting only: project closed shifts onto teams without changing payroll."""

TEAMS = {
    "Резуненка": ("Резуненко", "Сукачов", "Кусий", "Романов"),
    "Корчинського": ("Корчинський", "Майба Павло", "Чорний", "Корчинський молодший"),
    "Сукачова": ("Сукачов", "Кусий"),
}
# Assignments are context only, never a replacement for the shift's capture.
TEAM_AREAS = {
    "Резуненка": "Стіна 4",
    "Корчинського": "Тераса 8-9",
    "Сукачова": "Стіна 5 (Павла)",
}
RETIRED_TEAM = "Сукачова"
RETIRED_FROM = "2026-12-27"

# Membership is not an instruction to credit the same shift to both teams.
ALSO_IN = {"Сукачов": "Резуненка", "Кусий": "Резуненка"}
TEAM_OF = {name: team for team, names in TEAMS.items() for name in names if ALSO_IN.get(name) != team}
if len(TEAM_OF) + len(ALSO_IN) != sum(map(len, TEAMS.values())):
    raise ValueError("Не визначено команду для обліку часу")

ALIASES = {
    "володимир сукачов": "Сукачов", "марк": "Романов",
    "майба": "Майба Павло", "павло майба": "Майба Павло",
    "корчинський микола": "Корчинський молодший",
    **{name.casefold(): name for name in TEAM_OF},
}


def canonical(name):
    return ALIASES.get(" ".join(str(name).casefold().split()))


def teams_on(day):
    if day < RETIRED_FROM:
        return TEAMS
    return {name: people for name, people in TEAMS.items() if name != RETIRED_TEAM}


def validate_roster(roster, day=None):
    allowed = [set(teams_on(day))] if day is not None else [set(TEAMS), set(teams_on(RETIRED_FROM))]
    if (not isinstance(roster, dict) or roster.keys() != TEAM_OF.keys()
            or not all(isinstance(v, str) for v in roster.values()) or set(roster.values()) not in allowed):
        raise ValueError("Для часу кожного працівника потрібна одна команда. Команди не можуть бути порожніми.")
    return roster


def validate_also(roster, also):
    teams = set(roster.values())
    if not isinstance(also, dict) or any(
        worker not in roster or not isinstance(team, str) or team not in teams or roster[worker] == team
        for worker, team in also.items()
    ):
        raise ValueError("Перевірте додатковий склад команд.")
    return also


def retire_team(roster, also):
    # Promote existing membership once, before any later edits to the active teams.
    for worker, team in roster.items():
        if team == RETIRED_TEAM:
            base = ALSO_IN[worker] if TEAM_OF[worker] == RETIRED_TEAM else TEAM_OF[worker]
            preferred = also.get(worker)
            roster[worker] = preferred if preferred and preferred != RETIRED_TEAM else base
    return {n: t for n, t in also.items() if t != RETIRED_TEAM and roster[n] != t}


def assignments_on(changes, day):
    """Changes are sorted by effective Monday, then by revision, per worker."""
    roster = TEAM_OF.copy()
    also = ALSO_IN.copy()
    retired = False
    for monday, change in changes:
        if monday > day:
            break
        if monday >= RETIRED_FROM and not retired:
            also = retire_team(roster, also)
            retired = True
        # Older revisions contain just the mapping of worker to credited team.
        roster.update(change.get("moves", change))
        for worker, team in change.get("also", {}).items():
            if team:
                also[worker] = team
            else:
                also.pop(worker, None)
        also = {n: t for n, t in also.items() if roster[n] != t}
    if day >= RETIRED_FROM and not retired:
        also = retire_team(roster, also)
    return validate_roster(roster, day), validate_also(roster, also)


def valid_assists(teams, spans):
    # Each capture interval has exactly one destination, or "" for the home team.
    return (isinstance(teams, list) and isinstance(spans, list) and 0 < len(teams) == len(spans)
            and all(isinstance(team, str) and (not team or team in TEAMS) for team in teams))


def assistance_totals(row):
    if row.get("assist_issue"):
        raise ValueError("Не вдалося звірити інтервали допомоги з табелем.")
    if "assists" not in row:
        return {}
    from work_time_feed import valid_capture_spans
    spans = row.get("capture_spans")
    if not (valid_assists(row["assists"], spans)
            and valid_capture_spans(spans, row["worked"], row.get("general_work_seconds", 0))
            and row.get("start") is not None and int(spans[0][1]) == int(row["start"])
            and int(spans[-1][2]) == int(row["end"])):
        raise ValueError("Не вдалося звірити інтервали допомоги з табелем.")
    totals = {}
    for team, (_, _, _, seconds) in zip(row["assists"], spans):
        if team and seconds:
            totals[team] = totals.get(team, 0) + seconds
    return totals


def reconcile(rows, aliases=None, *, roster=None, also=None, changes=(), as_of=None):
    """Count each shift once. Transfer only already-credited net seconds."""
    aliases = aliases or {}
    ledger, excluded = {}, set()
    duplicates = 0
    for row in rows:
        uid, end = row["worker_id"], row["end"]
        if not uid or end is None:
            raise ValueError("Немає ID або часу закриття для звірки")
        person = aliases.get(uid, uid)
        key = person, end
        if row.get("team_excluded"):
            excluded.add(key)
            continue
        member = canonical(row.get("roster_name")) or canonical(row["name"])
        if member and canonical(row["name"]) not in (None, member):
            raise ValueError("Суперечливі імена у табелі та довіднику")
        entry = dict(row, member=member or row["name"], person=person, assistance=assistance_totals(row))
        if key in ledger:
            if any(entry[k] != ledger[key][k] for k in ("day", "member", "start", "worked", "capture", "assistance")):
                raise ValueError("Різні записи однієї зміни")
            duplicates += 1
        ledger[key] = entry
    for key in excluded:
        ledger.pop(key, None)

    last, identities = {}, {}
    for row in sorted(ledger.values(), key=lambda r: r["end"]):
        if identities.setdefault(row["person"], row["member"]) != row["member"]:
            raise ValueError("Один ID відповідає різним працівникам")
        worker = row["member"] if row["member"] in TEAM_OF else row["person"]
        if row["start"] is not None and row["start"] > row["end"]:
            raise ValueError("Час початку пізніший за закриття")
        if row["start"] is not None and row["start"] < last.get(worker, row["start"]):
            raise ValueError("Зміни одного працівника перетинаються")
        last[worker] = row["end"]

    def person(name):
        return {"name": name, "seconds": 0, "shifts": 0, "days": {}, "shift_days": {},
                "received": 0, "sent": 0}

    # A monthly view may span a transfer. Split by the official shift day, never by hours.
    fixed_roster = roster is not None and not changes
    if roster is None:
        current, default_also = assignments_on(changes, as_of or max((r["day"] for r in ledger.values()), default=RETIRED_FROM))
    else:
        current = validate_roster(roster, as_of)
        default_also = {n: t for n, t in ALSO_IN.items() if current[n] != t and t in current.values()}
    if also is None:
        also = default_also
    validate_also(current, also)
    people = {(current[name], name): person(name) for name in TEAM_OF}
    day_rosters = {}
    outside = {}
    for row in ledger.values():
        name, seconds, day = row["member"], row["worked"], row["day"]
        if name in current:
            if day not in day_rosters:
                day_rosters[day] = current if fixed_roster else assignments_on(changes, day)[0]
            home = day_rosters[day][name]
            entry = people.setdefault((home, name), person(name))
            for team, amount in row["assistance"].items():
                if team == home:
                    continue
                credit = people.setdefault((team, name), person(name))
                credit["seconds"] += amount
                credit["received"] += amount
                credit["days"][day] = credit["days"].get(day, 0) + amount
                entry["sent"] += amount
                seconds -= amount
        else:
            if row["assistance"]:
                raise ValueError("Для допомоги не визначено основну команду.")
            entry = outside.setdefault(row["person"], person(name))
        entry["seconds"] += seconds
        entry["shifts"] += 1
        entry["days"][day] = entry["days"].get(day, 0) + seconds
        entry["shift_days"][day] = entry["shift_days"].get(day, 0) + 1

    def group(name, members):
        return {"name": name, "members": members, "seconds": sum(m["seconds"] for m in members),
                "shifts": sum(m["shifts"] for m in members)}

    groups = []
    active = set(current.values())
    for team, baseline in TEAMS.items():
        order = dict.fromkeys((*baseline, *TEAM_OF))
        lineup = [n for n in order if current[n] == team or also.get(n) == team]
        credited = [people[team, n] for n in order if (team, n) in people]
        if team not in active and not credited:
            continue
        for member in credited:
            member["home"] = current[member["name"]] == team
        groups.append(dict(group(team, credited), area=TEAM_AREAS[team], lineup=lineup, archived=team not in active))
    other = group("Поза командами", list(outside.values()))
    total = sum(row["worked"] for row in ledger.values())
    assigned = sum(g["seconds"] for g in groups)
    if assigned + other["seconds"] != total or sum(g["shifts"] for g in groups) + other["shifts"] != len(ledger):
        raise ValueError("Не сходиться підсумок команд і табеля")
    return ledger, {"teams": groups, "outside": other, "also": also, "assigned": assigned, "seconds": total,
                    "shifts": len(ledger), "duplicates": duplicates, "excluded": len(excluded)}
