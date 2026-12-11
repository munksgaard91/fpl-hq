"""
Poster en automatisk gameweek-opsummering til Discord for FPL Draft-ligaen.

Kilde til data: FPL Draft's officielle API (draft.premierleague.com/api).
AI-tekst: Gemini API (kort, morsom opsummering af runden).
Destination: Discord webhook.

Køres af .github/workflows/league-update.yml på en cron. Er idempotent —
poster kun én gang pr. gameweek, styret af league-state.json i repoet.
"""
import json
import os
import sys
import urllib.request
import urllib.error

LEAGUE_ID = 668
STATE_FILE = "league-state.json"
PICKS_HISTORY_FILE = "picks-history.json"
TEAM_SNAPSHOT_FILE = "team-snapshot.json"

FPL_BASE = "https://fantasy.premierleague.com/api"
DRAFT_BASE = "https://draft.premierleague.com/api"

TEAM_NAMES = {
    1: 'Arsenal', 2: 'Aston Villa', 3: 'Bournemouth', 4: 'Brentford', 5: 'Brighton',
    6: 'Chelsea', 7: 'Coventry', 8: 'Crystal Palace', 9: 'Everton', 10: 'Fulham',
    11: 'Hull', 12: 'Ipswich', 13: 'Leeds', 14: 'Liverpool', 15: 'Man City',
    16: 'Man Utd', 17: 'Newcastle', 18: "Nott'm Forest", 19: 'Spurs', 20: 'Sunderland',
}


def fetch_json(url, attempts=4):
    """GET JSON with retries. FPL occasionally answers 403/429/5xx to GitHub's runner IPs."""
    import time
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "application/json",
    }
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code not in (403, 429, 500, 502, 503, 504) or i == attempts - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if i == attempts - 1:
                raise
        time.sleep(5 * (i + 1))


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"last_posted_event": 0, "last_ranks": {}, "last_transaction_count": 0}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def load_picks_history():
    if os.path.exists(PICKS_HISTORY_FILE):
        with open(PICKS_HISTORY_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_picks_history(history):
    with open(PICKS_HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def load_team_snapshot():
    if os.path.exists(TEAM_SNAPSHOT_FILE):
        with open(TEAM_SNAPSHOT_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_team_snapshot(snapshot):
    with open(TEAM_SNAPSHOT_FILE, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)


BIG_TRANSFER_THRESHOLD = 100  # sidste sæsons point - grænsen for at tælle som "stor nok" uden at være ejet


BIG_TRANSFER_THRESHOLD = 100  # sidste sæsons point - grænsen for at tælle som "stor nok" uden at være ejet


VAN_OEVELEN_ID = 554   # Kayne van Oevelen - reelt udlånt til Valencia, spiller ikke i vores liga
TZOLIS_ID = 557        # Christos Tzolis - hans RIGTIGE bevægelser bliver fejlagtigt logget under Van Oevelens ID


def get_corrected_element_status(element_status, transactions=None):
    """Se fpl_common.py's tilsvarende funktion - samme korrektion, delt formål.
    BEKRÆFTET (15. sep 2026, screenshot af Bottlers Anonymous' faktiske GW4-trup):
    Tzolis' rigtige transfers logges fejlagtigt under Van Oevelens ID i FPL's
    system. Sporer derfor Tzolis' rigtige ejer via Van Oevelens transaktioner,
    i stedet for en fast værdi."""
    tzolis_owner = 126623  # udgangspunkt: HernDog IF (bekræftet ejerskab fra GW1)
    if transactions:
        van_oevelen_txns = [
            t for t in transactions
            if t.get("result") == "a" and (t.get("element_in") == VAN_OEVELEN_ID or t.get("element_out") == VAN_OEVELEN_ID)
        ]
        if van_oevelen_txns:
            latest = max(van_oevelen_txns, key=lambda t: t["id"])
            tzolis_owner = latest["entry"] if latest.get("element_in") == VAN_OEVELEN_ID else None

    overrides = {VAN_OEVELEN_ID: None, TZOLIS_ID: tzolis_owner}
    corrected = []
    for es in element_status:
        eid = es.get("element")
        if eid in overrides:
            es = dict(es)
            es["owner"] = overrides[eid]
        corrected.append(es)
    return corrected


def fetch_last_season_stats(player_id):
    """Se build_site_data.py's tilsvarende funktion - samme logik, delt formål."""
    try:
        data = fetch_json(f"{FPL_BASE}/element-summary/{player_id}/")
        history_past = data.get("history_past", [])
        if not history_past:
            return None
        last = history_past[-1]
        if last.get("minutes", 0) < 900:
            return None
        return {"total_points": last.get("total_points", 0)}
    except Exception:
        return None


def format_transfer_news_line(t):
    if t["type"] == "new_to_league":
        return f"{t['player']} er ny i Premier League, hos {t['club']}"
    if t["type"] == "left_league":
        who = f" ({t['owner']})" if t.get("owner") else ""
        return f"{t['player']}{who} har forladt Premier League (var hos {t['old_club']})"
    who = f" ({t['owner']})" if t.get("owner") else ""
    return f"{t['player']}{who} skiftede fra {t['old_club']} til {t['new_club']}"


def get_league_transfer_news(bootstrap, element_status, entry_name_map, player_names, season_kicked_off):
    """
    Sporer ALLE Premier League-spillere (ikke kun ejede) for tre ting, kun ud
    fra FPL's egen bekræftede data - ikke AI, ikke søgning:
      1) Helt nye spillere i ligaen (dukker op i bootstrap-static for første gang)
      2) Klubskifte for eksisterende spillere - nævnes KUN hvis enten ejet i
         vores liga, eller en 'stor' spiller (>= BIG_TRANSFER_THRESHOLD point
         sidste sæson). Deler team-snapshot.json med build_site_data.py.
      3) Spillere der FORLADER ligaen (removed-flag slår til, eller forsvinder
         helt fra bootstrap-static). Altid nævnt hvis ejet, ellers samme
         'stor spiller'-tærskel.
    """
    owner_by_element = {es["element"]: es["owner"] for es in element_status if es.get("owner")}
    snapshot = load_team_snapshot()
    is_first_ever_run = not snapshot
    new_snapshot = {}
    news_items = []
    seen_ids = set()

    def is_notable(p, is_owned):
        if is_owned:
            return True
        if season_kicked_off:
            stats = fetch_last_season_stats(p["id"])
            last_points = stats["total_points"] if stats else 0
        else:
            last_points = p.get("total_points", 0)
        return last_points >= BIG_TRANSFER_THRESHOLD

    for p in bootstrap["elements"]:
        pid = p["id"]
        seen_ids.add(pid)
        current_team = p["team"]
        is_removed_now = bool(p.get("removed"))
        new_snapshot[str(pid)] = {"team": current_team, "removed": is_removed_now, "name": player_names.get(pid, "?")}
        prev = snapshot.get(str(pid))

        if prev is None:
            if not is_first_ever_run and not is_removed_now:
                news_items.append({"type": "new_to_league", "player": player_names.get(pid, "?"),
                                    "club": TEAM_NAMES.get(current_team, "?")})
            continue

        previous_team = prev.get("team") if isinstance(prev, dict) else prev
        was_removed = prev.get("removed", False) if isinstance(prev, dict) else False
        owner_entry_id = owner_by_element.get(pid)
        is_owned = owner_entry_id is not None

        if is_removed_now and not was_removed:
            if not is_notable(p, is_owned):
                continue
            news_items.append({"type": "left_league", "player": player_names.get(pid, "?"),
                                "owner": entry_name_map.get(owner_entry_id) if is_owned else None,
                                "old_club": TEAM_NAMES.get(previous_team, "?")})
        elif previous_team != current_team and not is_removed_now:
            if not is_notable(p, is_owned):
                continue
            news_items.append({
                "type": "transfer", "player": player_names.get(pid, "?"),
                "owner": entry_name_map.get(owner_entry_id) if is_owned else None,
                "old_club": TEAM_NAMES.get(previous_team, "?"),
                "new_club": TEAM_NAMES.get(current_team, "?"),
            })

    for pid_str, prev in snapshot.items():
        pid = int(pid_str)
        if pid in seen_ids:
            continue
        if isinstance(prev, dict) and prev.get("removed"):
            continue
        owner_entry_id = owner_by_element.get(pid)
        is_owned = owner_entry_id is not None
        news_items.append({
            "type": "left_league",
            "player": prev.get("name", "Ukendt spiller") if isinstance(prev, dict) else "Ukendt spiller",
            "owner": entry_name_map.get(owner_entry_id) if is_owned else None,
            "old_club": TEAM_NAMES.get(prev.get("team"), "?") if isinstance(prev, dict) else "?",
        })

    save_team_snapshot(new_snapshot)
    return news_items


def get_frozen_squad(entry_id, gw, picks_history):
    """
    FPL Draft's /entry/{id}/event/{gw} viste sig IKKE at være et pålideligt
    historisk øjebliksbillede - det kan reflektere en senere ændret trup, hvis
    nogen bytter spillere på en måde der ikke går gennem den sporede
    waiver/trade-log (bekræftet med et konkret, uforklaret tilfælde). Løsningen:
    første gang vi ser en gameweek, fryser vi picks-dataen permanent i
    picks-history.json. Alle senere kald genbruger den frosne kopi i stedet for
    at spørge FPL igen, så data aldrig kan "drifte" efter at være gemt.

    BEKRÆFTET (15. sep 2026): Tzolis' rigtige trup-placeringer bliver fejlagtigt
    logget under Van Oevelens ID (554) i FPL's rå picks-data, samme mønster som
    i element-status. Substituerer derfor 554->557 FØR fastfrysning, så den
    forkerte værdi aldrig låses ind i en ny gameweeks snapshot.
    """
    gw_key = f"GW{gw}"
    entry_key = str(entry_id)
    if gw_key in picks_history and entry_key in picks_history[gw_key]:
        return picks_history[gw_key][entry_key]

    picks = get_entry_gw_squad(entry_id, gw)
    if picks is None:
        return None
    for p in picks:
        if p.get("element") == VAN_OEVELEN_ID:
            p["element"] = TZOLIS_ID
    picks_history.setdefault(gw_key, {})[entry_key] = picks
    return picks


def find_latest_finished_event(bootstrap):
    """Finder seneste gameweek der er færdigspillet OG har låste bonuspoint."""
    candidates = [e for e in bootstrap["events"] if e["finished"] and e["data_checked"]]
    if not candidates:
        return None
    return max(candidates, key=lambda e: e["id"])


DA_WEEKDAYS = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag"]
DA_MONTHS = ["januar", "februar", "marts", "april", "maj", "juni", "juli",
             "august", "september", "oktober", "november", "december"]


def format_deadline_da(iso_ts):
    """Formatterer en UTC-ISO-timestamp til dansk, fx 'lørdag 29. august kl. 15:00'."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Copenhagen"))
    weekday = DA_WEEKDAYS[dt.weekday()]
    month = DA_MONTHS[dt.month - 1]
    return f"{weekday} {dt.day}. {month} kl. {dt.strftime('%H:%M')}"


def find_next_deadline(bootstrap):
    """
    Finder næste RELEVANTE deadline - dvs. tidligste gameweek hvis deadline
    stadig ligger i fremtiden. 'finished' bliver ikke True før alle kampe +
    bonuspoint er bekræftet, hvilket kan tage dage efter deadline er passeret,
    så vi kan IKKE bare filtrere på 'not finished'.
    """
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    upcoming = []
    for e in bootstrap["events"]:
        deadline = datetime.fromisoformat(e["deadline_time"].replace("Z", "+00:00"))
        if deadline > now:
            upcoming.append(e)
    if not upcoming:
        return None
    nxt = min(upcoming, key=lambda e: e["id"])
    return nxt["id"], nxt["deadline_time"]


def get_owned_player_news(bootstrap, element_status, entry_name_map):
    """Finder skader/status-flag KUN for spillere ejet i vores liga — relevant, ikke generisk støj."""
    by_id = {p["id"]: p for p in bootstrap["elements"]}
    owner_by_element = {es["element"]: es["owner"] for es in element_status if es.get("owner")}
    lines = []
    for element_id, owner_entry_id in owner_by_element.items():
        p = by_id.get(element_id)
        if not p or p["status"] == "a" or not p.get("news"):
            continue
        fn = (p.get("first_name") or "").strip()
        sn = (p.get("second_name") or "").strip()
        name = (fn + " " + sn).strip() or p["web_name"]
        owner_name = entry_name_map.get(owner_entry_id, f"Entry {owner_entry_id}")
        lines.append(f"{name} ({owner_name}): {p['news']}")
    return lines


def get_live_elements_normalized(live):
    """
    FPL's /event/{gw}/live returnerer 'elements' som et dict (nøglet på spiller-ID
    som streng) MENS en gameweek er i gang, men som en LISTE (hvert element med sit
    eget 'id'-felt) når gameweeken er markeret helt færdig. Bekræftet begge dele
    direkte - denne normaliserer til en liste af (player_id, stats_dict).
    """
    elements = live.get("elements", {})
    if isinstance(elements, dict):
        return [(int(pid), d) for pid, d in elements.items()]
    return [(item["id"], item) for item in elements]


def get_worst_discipline(live, element_status, entry_name_map, player_names):
    """
    Finder manageren/managerne med flest kort blandt deres ejede spillere denne
    gameweek. Tie-break: flest røde kort først, dernæst flest gule. Hvis stadig
    lige, nævnes ALLE tilfælde. Returnerer None hvis ingen kort er uddelt
    overhovedet i hele ligaen denne uge - feltet skal så udelades helt.
    """
    stats_by_id = {pid: pdata["stats"] for pid, pdata in get_live_elements_normalized(live)}
    owner_by_element = {es["element"]: es["owner"] for es in element_status if es.get("owner")}

    cards_by_entry = {}
    for pid, owner in owner_by_element.items():
        stats = stats_by_id.get(pid)
        if not stats:
            continue
        yellow = stats.get("yellow_cards", 0)
        red = stats.get("red_cards", 0)
        if not yellow and not red:
            continue
        entry = cards_by_entry.setdefault(owner, {"yellow": 0, "red": 0, "players": []})
        entry["yellow"] += yellow
        entry["red"] += red
        entry["players"].append(player_names.get(pid, "?"))

    if not cards_by_entry:
        return None

    max_red = max(c["red"] for c in cards_by_entry.values())
    candidates = [eid for eid, c in cards_by_entry.items() if c["red"] == max_red]
    max_yellow = max(cards_by_entry[eid]["yellow"] for eid in candidates)
    winners = [eid for eid in candidates if cards_by_entry[eid]["yellow"] == max_yellow]

    parts = []
    for eid in winners:
        c = cards_by_entry[eid]
        ename = entry_name_map.get(eid, "?")
        card_bits = []
        if c["red"]:
            card_bits.append(f"{c['red']} rødt")
        if c["yellow"]:
            card_bits.append(f"{c['yellow']} gult")
        players_str = ", ".join(c["players"])
        parts.append(f"{ename} med {' og '.join(card_bits)} kort ({players_str})")

    return " — også lige så slemt: ".join(parts) if len(parts) > 1 else parts[0]


def get_top_gw_performers(bootstrap, live, top_n=3):
    """Top-scorere i HELE Premier League denne gameweek (ikke kun i vores liga) — ægte data, ikke gæt."""
    by_id = {p["id"]: p for p in bootstrap["elements"]}
    scored = []
    for pid, pdata in get_live_elements_normalized(live):
        pts = pdata["stats"]["total_points"]
        if pts <= 0:
            continue
        p = by_id.get(pid)
        if not p:
            continue
        fn = (p.get("first_name") or "").strip()
        sn = (p.get("second_name") or "").strip()
        name = (fn + " " + sn).strip() or p["web_name"]
        scored.append((pts, name))
    scored.sort(reverse=True)
    return scored[:top_n]


POS_MAP = {'GKP': 'GK', 'DEF': 'DEF', 'MID': 'MID', 'FWD': 'FWD'}


def get_player_positions(bootstrap):
    et = {e["id"]: POS_MAP[e["singular_name_short"]] for e in bootstrap["element_types"]}
    return {p["id"]: et[p["element_type"]] for p in bootstrap["elements"]}


def get_tottenham_result(bootstrap, live):
    """Tjekker om Tottenham (team_id 19) tabte eller spillede uafgjort denne gameweek."""
    SPURS_ID = 19
    for fx in live.get("fixtures", []):
        if not fx.get("finished"):
            continue
        if fx["team_h"] == SPURS_ID or fx["team_a"] == SPURS_ID:
            spurs_home = fx["team_h"] == SPURS_ID
            spurs_score = fx["team_h_score"] if spurs_home else fx["team_a_score"]
            opp_score = fx["team_a_score"] if spurs_home else fx["team_h_score"]
            if spurs_score is None or opp_score is None:
                return None
            if spurs_score < opp_score:
                return f"Tottenham TABTE {spurs_score}-{opp_score}"
            if spurs_score == opp_score:
                return f"Tottenham spillede uafgjort {spurs_score}-{opp_score}"
            return None  # de vandt, ingen særlig svining påkrævet
    return None


def get_player_names(bootstrap):
    # Bruger FPL's eget 'web_name' - det navn der reelt bruges (fx "Raya", "Thiago"),
    # ikke det fulde juridiske navn (fx "David Raya Martín").
    return {p["id"]: p["web_name"] for p in bootstrap["elements"]}


def get_entry_gw_squad(entry_id, event_id):
    """Henter en managers picks for en given gameweek. Returnerer None hvis ingen data."""
    url = f"{DRAFT_BASE}/entry/{entry_id}/event/{event_id}"
    try:
        data = fetch_json(url)
    except urllib.error.HTTPError:
        return None
    if not isinstance(data, dict) or "picks" not in data:
        return None
    return data["picks"]


def run_season_kickoff():
    """
    Engangs-besked til sæsonstart: ønsker held og lykke, opsummerer de waivers/trades
    folk har lavet i preseason. Bruger samme humor/tone som de normale GW-opdateringer,
    men er ikke en gameweek-rapport - ingen stilling/bedste-spiller-data findes endnu.
    Trigges kun manuelt (SEASON_KICKOFF=true), påvirker ikke last_posted_event-state.
    """
    bootstrap = fetch_json(f"{FPL_BASE}/bootstrap-static/")
    next_deadline = find_next_deadline(bootstrap)
    player_names = get_player_names(bootstrap)

    league = fetch_json(f"{DRAFT_BASE}/league/{LEAGUE_ID}/details")
    entry_name_map = {}
    for e in league["league_entries"]:
        entry_name_map[e["id"]] = e["entry_name"]
        entry_name_map[e["entry_id"]] = e["entry_name"]

    trans_data = fetch_json(f"{DRAFT_BASE}/draft/league/{LEAGUE_ID}/transactions")
    accepted = [t for t in trans_data.get("transactions", []) if t.get("result") == "a"]
    kind_labels = {"w": "Waiver", "f": "Free agent", "t": "Trade"}
    by_entry = {}
    for t in accepted:
        kind = kind_labels.get(t.get("kind"), t.get("kind", "transaction"))
        entry_id = t.get("entry")
        in_name = player_names.get(t.get("element_in"), f"spiller {t.get('element_in')}")
        out_name = player_names.get(t.get("element_out"))
        desc = f"{in_name} ind, {out_name} ud" if out_name else f"{in_name} ind"
        by_entry.setdefault(entry_id, []).append(f"{desc} ({kind})")
    trans_lines = []
    for entry_id, moves in by_entry.items():
        ename = entry_name_map.get(entry_id, f"Entry {entry_id}")
        trans_lines.append(f"**{ename}**")
        trans_lines.extend(moves)
        trans_lines.append("")

    deadline_line = "Ukendt — tjek draft.premierleague.com"
    if next_deadline:
        next_gw, deadline_ts = next_deadline
        deadline_line = f"GW{next_gw}: {format_deadline_da(deadline_ts)}"

    context = f"""I dag starter Premier League-sæsonen 2026/27, og dermed også vores FPL Draft-liga
"{league['league']['name']}" for alvor - GW1-deadline er {deadline_line}.

TRANSFERS LAVET I PRESEASON (waivers/trades siden draften):
{chr(10).join(trans_lines) if trans_lines else "Ingen waivers eller trades er lavet endnu."}
"""

    prompt = (
        "Du skriver en kort kickoff-besked (180-200 ord, på dansk) til en lille FPL Draft-liga "
        "mellem venner, til at poste i Discord - sæsonen starter i dag. Skriv i Discord-markdown "
        "(**fed** på navne), del op i korte afsnit, gerne et par relevante emojis, ikke overdrevet.\n\n"
        "Ønsk holdene held og lykke for sæsonen, og opsummér/kommentér på de transfers/waivers folk "
        "har lavet i preseason - vær gerne drillende og letsindig omkring valgene (kammeratligt, ikke "
        "ondskabsfuldt), præcis samme stil som vores almindelige gameweek-opdateringer. Brug KUN "
        "dataen herunder, opfind ALDRIG noget som helst der ikke er givet - ingen spillerpræstationer, "
        "skader, klubskifter, kampresultater eller andre nyheder du ikke kender. Brug ALDRIG egen "
        "baggrundsviden om spillere eller klubber (dette er en fiktiv liga-sæson).\n\n"
        f"Data:\n{context}"
    )
    summary_text = call_gemini_raw(prompt)

    if summary_text is None:
        print("Springer sæsonstart-besked over pga. Gemini-fejl - kør igen senere.", file=sys.stderr)
        return

    webhook = os.environ["DISCORD_WEBHOOK_URL"]
    embed = {
        "title": "⚽ Sæsonstart!",
        "description": summary_text,
        "color": 2926465,
        "footer": {"text": f"Første deadline: {deadline_line}\nData hentet fra FPL API, fejl kan forekomme"},
    }
    discord_body = json.dumps({
        "username": "Update Bot", "content": "@everyone",
        "embeds": [embed], "allowed_mentions": {"parse": ["everyone"]},
    }).encode("utf-8")

    if os.environ.get("DRY_RUN", "").lower() == "true":
        print("=== DRY_RUN: intet sendt til Discord, dette er hvad der VILLE være sendt ===")
        print(json.dumps(json.loads(discord_body), ensure_ascii=False, indent=2))
        print("=== DRY_RUN slut ===")
        return

    discord_req = urllib.request.Request(
        webhook, data=discord_body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; drafthq-bot/1.0; +https://github.com/munksgaard91/fpl-hq)",
        },
        method="POST",
    )
    with urllib.request.urlopen(discord_req, timeout=20) as resp:
        print("Sæsonstart-besked postet, Discord response:", resp.status)



TRANSFER_NEWS_STATE_FILE = "transfer-news-state.json"
# Bootstrap-værdi: de 6 kendte GW1-transaktioner der lå der FØR denne funktion
# fandtes. Bruges kun som udgangspunkt hvis state-filen ikke findes endnu.
INITIAL_KNOWN_TRANSACTION_IDS = {347294, 347638, 347914, 348087, 836238, 836364}


def load_transfer_news_state():
    if os.path.exists(TRANSFER_NEWS_STATE_FILE):
        with open(TRANSFER_NEWS_STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"last_posted_id": max(INITIAL_KNOWN_TRANSACTION_IDS)}


def save_transfer_news_state(state):
    with open(TRANSFER_NEWS_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def get_upcoming_relevant_fixtures(bootstrap, gw_id, element_status):
    """Kun kampe hvor mindst én ejet spillers klub er involveret - undgår at liste
    kampe der reelt er irrelevante for vores liga."""
    by_id = {p["id"]: p for p in bootstrap["elements"]}
    owned_clubs = set()
    for es in element_status:
        if es.get("owner"):
            p = by_id.get(es["element"])
            if p:
                owned_clubs.add(p["team"])

    fixtures = fetch_json(f"{FPL_BASE}/fixtures/?event={gw_id}")
    fixtures.sort(key=lambda f: f["kickoff_time"])
    relevant = [f for f in fixtures if f["team_h"] in owned_clubs or f["team_a"] in owned_clubs]

    from datetime import datetime, timedelta
    lines = []
    for f in relevant:
        h = TEAM_NAMES.get(f["team_h"], "?")
        a = TEAM_NAMES.get(f["team_a"], "?")
        dt_da = datetime.fromisoformat(f["kickoff_time"].replace("Z", "+00:00")).astimezone(__import__("zoneinfo").ZoneInfo("Europe/Copenhagen"))
        weekday = DA_WEEKDAYS[dt_da.weekday()]
        month = DA_MONTHS[dt_da.month - 1]
        lines.append(f"{weekday} {dt_da.day}. {month} kl. {dt_da.strftime('%H:%M')} — {h} v {a}")
    return lines


def get_biggest_transferred_player_thumbnail(bootstrap, transactions):
    """Blandt spillere involveret i transaktionerne, find den med flest point i
    INDEVÆRENDE sæson og byg et billede-link til ham - viser den mest kendte af
    de transfererede spillere, ikke bogstaveligt tilfældig."""
    by_id = {p["id"]: p for p in bootstrap["elements"]}
    involved_ids = set()
    for t in transactions:
        if t.get("element_in"):
            involved_ids.add(t["element_in"])
        if t.get("element_out"):
            involved_ids.add(t["element_out"])

    best_player = None
    best_points = -1
    for pid in involved_ids:
        p = by_id.get(pid)
        if not p:
            continue
        pts = p.get("total_points", 0)
        if pts > best_points:
            best_points = pts
            best_player = p

    if best_player and best_player.get("photo"):
        photo_code = best_player["photo"].replace(".jpg", "")
        return f"https://resources.premierleague.com/premierleague/photos/players/250x250/p{photo_code}.png"
    return None


# GitHub-cron bliver droslet (huller på op til ~7 timer), så vinduet er bredt. State-filen
# (last_pregw_gw_id) sikrer at beskeden kun sendes én gang pr. GW.
PREGW_WINDOW_HOURS = 8


def run_pre_gameweek():
    """
    Automatisk, trigges hver time via main() - men SENDER kun i vinduet omkring
    1 time før næste deadline, og kun én gang pr. deadline (sporet i
    transfer-news-state.json). Indeholder kampprogram (kun kampe med ejede
    spilleres klubber) + waivers/trades siden sidst. Springer Gemini-kaldet
    helt over hvis der ikke er nogen nye transaktioner (sparer omkostning) -
    bruger i stedet en simpel, statisk intro.
    """
    bootstrap = fetch_json(f"{FPL_BASE}/bootstrap-static/")
    player_names = get_player_names(bootstrap)

    next_deadline = find_next_deadline(bootstrap)
    if not next_deadline:
        print("Ingen kommende deadline fundet - springer over.", file=sys.stderr)
        return
    next_gw_id, deadline_ts = next_deadline

    # Manuel override: PREGW_GW=6 tvinger Pre-GW for en bestemt (evt. allerede låst) GW.
    override_gw = os.environ.get("PREGW_GW", "").strip()
    if override_gw.isdigit():
        ev = next((e for e in bootstrap["events"] if e["id"] == int(override_gw)), None)
        if ev:
            next_gw_id, deadline_ts = ev["id"], ev["deadline_time"]

    from datetime import datetime, timezone
    deadline_dt = datetime.fromisoformat(deadline_ts.replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    hours_until_deadline = (deadline_dt - now).total_seconds() / 3600

    force_test = os.environ.get("PRE_GAMEWEEK", "").lower() == "true"
    news_state = load_transfer_news_state()

    if not force_test:
        if not (0 <= hours_until_deadline <= PREGW_WINDOW_HOURS):
            print(f"Uden for {PREGW_WINDOW_HOURS}-timers-vinduet ({hours_until_deadline:.1f} timer til deadline) - springer over.", file=sys.stderr)
            return
        if news_state.get("last_pregw_gw_id") == next_gw_id:
            print(f"Pre-gameweek-besked allerede sendt for GW{next_gw_id} - springer over.", file=sys.stderr)
            return

    league = fetch_json(f"{DRAFT_BASE}/league/{LEAGUE_ID}/details")
    entry_name_map = {}
    for e in league["league_entries"]:
        entry_name_map[e["id"]] = e["entry_name"]
        entry_name_map[e["entry_id"]] = e["entry_name"]

    element_status_raw = fetch_json(f"{DRAFT_BASE}/league/{LEAGUE_ID}/element-status")["element_status"]
    raw_transactions_all = fetch_json(f"{DRAFT_BASE}/draft/league/{LEAGUE_ID}/transactions").get("transactions", [])
    element_status = get_corrected_element_status(element_status_raw, raw_transactions_all)

    fixture_lines = get_upcoming_relevant_fixtures(bootstrap, next_gw_id, element_status)

    last_posted_id = news_state.get("last_posted_id", 0)
    accepted = [t for t in raw_transactions_all if t.get("result") == "a"]
    new_ones = [t for t in accepted if t["id"] > last_posted_id]
    # Sikkerhedsnet: ved manglende/nulstillet state må vi aldrig dumpe hele historikken.
    # FPL tagger hver transaktion med den GW den gælder for ("event") - kun dem tæller her.
    new_ones = [t for t in new_ones if t.get("event") == next_gw_id]
    highest_id_seen = max((t["id"] for t in accepted), default=last_posted_id)

    trades = [t for t in new_ones if t.get("kind") == "t"]
    waivers = [t for t in new_ones if t.get("kind") in ("w", "f")]

    def format_line(t):
        kind_label = "Waiver" if t.get("kind") == "w" else "Fri agent"
        in_name = player_names.get(t.get("element_in"), f"spiller {t.get('element_in')}")
        out_name = player_names.get(t.get("element_out"))
        ename = entry_name_map.get(t.get("entry"), f"Entry {t.get('entry')}")
        desc = f"{in_name} ind, {out_name} ud" if out_name else f"{in_name} ind"
        return f"**{ename}**: {desc} ({kind_label})"

    def format_trade_line(t):
        in_name = player_names.get(t.get("element_in"), f"spiller {t.get('element_in')}")
        out_name = player_names.get(t.get("element_out"), f"spiller {t.get('element_out')}")
        ename = entry_name_map.get(t.get("entry"), f"Entry {t.get('entry')}")
        return f"**{ename}**: {in_name} ind, {out_name} ud (Trade)"

    deadline_line_da = format_deadline_da(deadline_ts)
    thumbnail_url = get_biggest_transferred_player_thumbnail(bootstrap, new_ones) if new_ones else None

    locked = hours_until_deadline < 0
    if trades or waivers:
        context = (
            (f"GW{next_gw_id} er netop gået i gang (deadline er passeret)." if locked else f"Der er snart deadline for GW{next_gw_id}.")
            + f" {len(trades)} trade(s) og {len(waivers)} "
            f"waiver(s)/fri agent-hentning(er) er gået igennem siden sidst i vores FPL Draft-liga "
            f"\"{league['league']['name']}\".\n"
            + "\n".join(format_trade_line(t) for t in trades)
            + "\n" + "\n".join(format_line(t) for t in waivers)
        )
        prompt = (
            "Skriv en KORT, hypende introsætning (maks 40 ord, på dansk, letsindig/kammeratlig tone) til en "
            "Discord-besked der varsler at gameweeken starter/deadline nærmer sig, og opsummerer ugens waivers/trades i "
            "en lille FPL Draft-liga mellem venner. Brug KUN dataen givet, opfind ALDRIG noget som helst der "
            "ikke fremgår af den. Brug ALDRIG egen baggrundsviden om spillere eller klubber (dette er en "
            "fiktiv liga-sæson).\n\n"
            f"{context}"
        )
        intro = call_gemini_raw(prompt)
        summary_text = intro if intro is not None else (f"GW{next_gw_id} er i gang! Her er de seneste waivers/trades." if locked else f"Snart deadline for GW{next_gw_id}! Få styr på sidste waivers/trades.")
    else:
        # Ingen transaktioner - intet Gemini-kald nødvendigt, sparer omkostning.
        summary_text = (f"GW{next_gw_id} er i gang! Stille på transfer-fronten, men her er ugens kampprogram." if locked else f"Snart deadline for GW{next_gw_id}! Stille på transfer-fronten, men her er ugens kampprogram.")

    lines = [summary_text, "", "**⚽ Jeres kampprogram**"]
    lines.extend(fixture_lines if fixture_lines else ["Ingen kampe fundet for ejede klubber denne uge."])
    lines.append("")
    if trades:
        lines.append("**🔄 Trades**")
        lines.append(truncate_for_discord_field([format_trade_line(t) for t in trades]))
        lines.append("")
    if waivers:
        lines.append("**📝 Waivers & frie agenter**")
        lines.append(truncate_for_discord_field([format_line(t) for t in waivers]))
        lines.append("")
    if not locked:
        lines.append(f"-# Der er nu frie transfers indtil deadline ({deadline_line_da}) — det betyder I kan hente frie spillere med det samme, uden at vente på en waiver-runde.")

    description = "\n".join(lines)
    footer_text = "Data hentet fra FPL API, fejl kan forekomme"

    embed = {"title": "📰 Pre-Gameweek", "description": description, "color": 2926465, "footer": {"text": footer_text}}
    if thumbnail_url:
        embed["thumbnail"] = {"url": thumbnail_url}

    if os.environ.get("DRY_RUN", "").lower() == "true":
        print("=== DRY_RUN: intet sendt til Discord, dette er hvad der VILLE være sendt ===")
        print(json.dumps({"embeds": [embed]}, ensure_ascii=False, indent=2))
        print("=== DRY_RUN slut ===")
        return

    webhook = os.environ["DISCORD_WEBHOOK_URL"]
    body = json.dumps({
        "username": "Update Bot", "content": "@everyone",
        "embeds": [embed],
        "allowed_mentions": {"parse": ["everyone"]},
    }).encode("utf-8")
    req = urllib.request.Request(
        webhook, data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; drafthq-bot/1.0; +https://github.com/munksgaard91/fpl-hq)",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        print("Pre-gameweek-besked postet, Discord response:", resp.status)
    save_transfer_news_state({"last_posted_id": highest_id_seen, "last_pregw_gw_id": next_gw_id})
    print(f"transfer-news-state.json opdateret, last_posted_id={highest_id_seen}, last_pregw_gw_id={next_gw_id}")


def main():
    # Sikrer filen ALTID findes på disk, uanset hvilken gren nedenfor der kører
    # - forhindrer 'git add transfer-news-state.json' i at fejle med "did not
    # match any files" hvis ingen af de øvrige kald når at oprette den (fx hvis
    # Pre-Gameweek springer over pga. tidsvinduet, og GW-beskeden heller ikke
    # rører denne fil).
    if not os.path.exists(TRANSFER_NEWS_STATE_FILE):
        save_transfer_news_state(load_transfer_news_state())

    if os.environ.get("SEASON_KICKOFF", "").lower() == "true":
        run_season_kickoff()
        return
    if os.environ.get("PRE_GAMEWEEK", "").lower() == "true":
        # Eksplicit, isoleret manuel/test-kørsel af KUN pre-gameweek-tjekket.
        run_pre_gameweek()
        return

    # Normal, planlagt kørsel: tjek BEGGE i samme kørsel. run_pre_gameweek()
    # har sin egen "kun handl hvis inden for 1-times-vinduet"-logik indbygget,
    # så det er trygt at kalde den her hver gang uden ekstra omkostning når
    # den ikke er relevant.
    try:
        run_pre_gameweek()
    except Exception as e:  # en fejl i Pre-GW må aldrig blokere GW-beskeden
        print(f"Pre-GW fejlede (ignoreret): {e!r}", file=sys.stderr)

    state = load_state()
    picks_history = load_picks_history()
    test_mode = os.environ.get("FORCE_TEST", "").lower() == "true"

    bootstrap = fetch_json(f"{FPL_BASE}/bootstrap-static/")
    latest_event = find_latest_finished_event(bootstrap)

    if latest_event is None and not test_mode:
        print("Ingen færdigspillet gameweek endnu — intet at poste.")
        return

    if latest_event is None and test_mode:
        gw = 0  # ingen rigtig gameweek er færdig endnu
    else:
        gw = latest_event["id"]
        if gw <= state["last_posted_event"] and not test_mode:
            print(f"GW{gw} er allerede postet. Intet nyt.")
            return

    player_names = get_player_names(bootstrap)
    player_positions = get_player_positions(bootstrap)

    league = fetch_json(f"{DRAFT_BASE}/league/{LEAGUE_ID}/details")

    # IMPORTANT: FPL Draft uses two different IDs per manager that do NOT always match:
    #   - league_entries[].entry_id  -> the manager's global FPL account ID (needed for
    #     per-entry endpoints like /entry/{id}/event/{gw})
    #   - league_entries[].id        -> the league-scoped membership ID (this is what
    #     standings[].league_entry and matches[] actually reference)
    # We build one name lookup keyed by BOTH ids, and a separate map from league-scoped id
    # to the real entry_id for calls that need it.
    entry_name_map = {}
    entry_id_by_league_id = {}
    for e in league["league_entries"]:
        entry_name_map[e["id"]] = e["entry_name"]
        entry_name_map[e["entry_id"]] = e["entry_name"]
        entry_id_by_league_id[e["id"]] = e["entry_id"]

    real_entry_ids = [e["entry_id"] for e in league["league_entries"]]

    # -------- live points for the gameweek (hentes én gang, bruges flere steder) --------
    if gw > 0:
        live = fetch_json(f"{FPL_BASE}/event/{gw}/live")
        live_points = dict(
            (pid, pdata["stats"]["total_points"]) for pid, pdata in get_live_elements_normalized(live)
        )
    else:
        live = {"elements": {}}
        live_points = {}

    # -------- injury/news for owned players (altid aktuel, kræver ikke en spillet gameweek) --------
    element_status = fetch_json(f"{DRAFT_BASE}/league/{LEAGUE_ID}/element-status")["element_status"]
    raw_transactions_for_correction = fetch_json(f"{DRAFT_BASE}/draft/league/{LEAGUE_ID}/transactions").get("transactions", [])
    element_status = get_corrected_element_status(element_status, raw_transactions_for_correction)
    owned_injury_lines = get_owned_player_news(bootstrap, element_status, entry_name_map)
    league_transfer_news = get_league_transfer_news(bootstrap, element_status, entry_name_map, player_names, gw > 0)
    discipline_line = get_worst_discipline(live, element_status, entry_name_map, player_names) if gw > 0 else None

    # -------- top overall PL performers + Tottenham-resultat (kræver reelt spillede kampe) --------
    if gw > 0:
        top_performers = get_top_gw_performers(bootstrap, live)
        tottenham_result = get_tottenham_result(bootstrap, live)
    else:
        top_performers = []
        tottenham_result = None

    # -------- per-entry squad + gw score (keyed by real entry_id) --------
    entry_gw_points = {}
    biggest_bench_regret = None  # (diff, entry_id, bench_name, bench_pts, starter_name, starter_pts)
    entry_best_player = {}   # entry_id -> (player_id, points)
    entry_worst_player = {}  # entry_id -> (player_id, points)
    league_best = None   # (points, player_id, entry_id)
    league_worst = None  # (points, player_id, entry_id)

    if gw > 0:
        for entry_id in real_entry_ids:
            picks = get_frozen_squad(entry_id, gw, picks_history)
            if not picks:
                continue
            starters = [p for p in picks if p.get("position", 0) <= 11]
            bench = [p for p in picks if p.get("position", 0) > 11]
            total = 0
            best = None
            worst = None
            for pick in starters:
                pid = pick["element"]
                pts = live_points.get(pid, 0)
                total += pts
                if best is None or pts > best[1]:
                    best = (pid, pts)
                if worst is None or pts < worst[1]:
                    worst = (pid, pts)
                if league_best is None or pts > league_best[0]:
                    league_best = (pts, pid, entry_id)
                if league_worst is None or pts < league_worst[0]:
                    league_worst = (pts, pid, entry_id)
            bench_total = sum(live_points.get(p["element"], 0) for p in bench)
            entry_gw_points[entry_id] = total
            if best:
                entry_best_player[entry_id] = best
            if worst:
                entry_worst_player[entry_id] = worst

            # Kun "regret" hvis en bænkspiller reelt slog den svageste starter på samme position.
            for bp in bench:
                bpid = bp["element"]
                bpts = live_points.get(bpid, 0)
                bpos = player_positions.get(bpid)
                for sp in starters:
                    spid = sp["element"]
                    spts = live_points.get(spid, 0)
                    spos = player_positions.get(spid)
                    if bpos != spos or bpts <= spts:
                        continue
                    diff = bpts - spts
                    if biggest_bench_regret is None or diff > biggest_bench_regret[0]:
                        biggest_bench_regret = (
                            diff, entry_id,
                            player_names.get(bpid, bpid), bpts,
                            player_names.get(spid, spid), spts,
                        )

    # -------- standings (cumulative, from league details) --------
    standings = sorted(league["standings"], key=lambda s: -(s["total"] or 0))
    current_ranks = {}
    standings_lines = []
    for i, s in enumerate(standings, start=1):
        eid = s["league_entry"]
        current_ranks[str(eid)] = i
        name = entry_name_map.get(eid, f"Entry {eid}")
        real_id = entry_id_by_league_id.get(eid)
        gw_pts = entry_gw_points.get(real_id)
        gw_suffix = f" *(+{gw_pts} denne uge)*" if gw_pts is not None else ""
        prefix = "🏆" if i == 1 else f"{i}."
        standings_lines.append(f"{prefix} **{name}** — {s['total']} point{gw_suffix}")

    point_gap = None
    if len(standings) >= 2:
        point_gap = (standings[0]["total"] or 0) - (standings[-1]["total"] or 0)

    last_place_name = None
    if standings:
        last_eid = standings[-1]["league_entry"]
        last_place_name = entry_name_map.get(last_eid, f"Entry {last_eid}")

    # -------- assemble context for Gemini --------
    best_line = "Ingen data"
    if league_best:
        pts, pid, eid = league_best
        best_line = f"{player_names.get(pid, pid)} ({entry_name_map.get(eid,'?')}) — {pts} point"
    worst_line = "Ingen data"
    if league_worst:
        pts, pid, eid = league_worst
        worst_line = f"{player_names.get(pid, pid)} ({entry_name_map.get(eid,'?')}) — {pts} point"

    bench_line = None
    if biggest_bench_regret:
        diff, eid, bname, bpts, sname, spts = biggest_bench_regret
        bench_line = (
            f"{entry_name_map.get(eid, '?')} lod **{bname}** ({bpts} point) sidde på bænken "
            f"i stedet for **{sname}** ({spts} point) — {diff} point forærede væk"
        )

    context = f"""Gameweek {gw if gw > 0 else '(TEST — ingen rigtig gameweek endnu)'} i vores FPL Draft-liga "{league['league']['name']}".

STILLING:
{chr(10).join(standings_lines)}

Pointforskel mellem 1. og sidsteplads: {point_gap} point.

BEDSTE ENKELTSPILLER DENNE UGE: {best_line}
DÅRLIGSTE ENKELTSPILLER DENNE UGE (blandt startere): {worst_line}
STØRSTE "OUCH" PÅ BÆNKEN: {bench_line if bench_line else "Ingen — ingen bænkspiller ville reelt have gjort en forskel denne uge."}

SKADER/STATUS PÅ EJEDE SPILLERE (fra FPL's officielle data, kun nævn hvis relevant):
{chr(10).join(owned_injury_lines) if owned_injury_lines else "Ingen kendte skader på ejede spillere lige nu."}

BEKRÆFTEDE KLUBSKIFTER/NYE SPILLERE/SPILLERE DER HAR FORLADT LIGAEN SIDEN SIDST (fra FPL's officielle data):
{chr(10).join(format_transfer_news_line(t) for t in league_transfer_news) if league_transfer_news else "Ingen registrerede klubskifter, nye spillere eller afgange siden sidst."}

TOP PRÆSTATIONER I HELE PREMIER LEAGUE DENNE UGE (uafhængigt af vores liga, til generel PL-flavor):
{chr(10).join(f"{name} — {pts} point" for pts, name in top_performers) if top_performers else "Ingen data."}

TOTTENHAM-REGEL: {tottenham_result if tottenham_result else "Tottenham vandt eller spillede ikke denne uge — ingen særlig omtale nødvendig."}
"""
    if gw == 0:
        context += "\n(Dette er 'Gameweek 0' — en forhåndsvisning før sæsonstart, så ligaen kan se hvordan beskeden ser ud. Alle tal er 0/tomme, det er forventet. Skriv opsummeringen som en sjov, uskyldig forsmag, ikke som en rigtig gameweek med resultater.)"

    manual_roast = os.environ.get("ROAST_TARGET", "").strip() or None
    # Uden manuel override: roast automatisk sidstepladsen + ejeren af ugens dårligste spiller —
    # ingen grund til at nogen skal bede om det, tallene peger jo allerede på hvem.
    roast_target = manual_roast or last_place_name
    summary_text = call_gemini(context, roast_target, forced=bool(manual_roast))

    if summary_text is None:
        # Begge Gemini-forsøg fejlede. Springer HELE posten over i stedet for at
        # sende en synligt degraderet besked til @everyone - state opdateres IKKE,
        # så næste planlagte kørsel (om få timer) prøver hele gameweeken igen fra
        # bunden, formentlig når Google's midlertidige problem er væk.
        print("Springer post over pga. Gemini-fejl - prøves igen ved næste kørsel.", file=sys.stderr)
        return

    next_deadline = find_next_deadline(bootstrap)
    deadline_line = "Ukendt — tjek draft.premierleague.com"
    if next_deadline:
        next_gw, deadline_ts = next_deadline
        # Feltet handler specifikt om trades/waivers, så det skal vise
        # WAIVER-deadline (GW-deadline minus 24 timer, jf. FPL's egen
        # waivers_before_deadline_hours-indstilling), ikke selve kampdeadline -
        # og i dansk tid, ikke rå UTC.
        from datetime import datetime, timedelta
        deadline_dt = datetime.fromisoformat(deadline_ts.replace("Z", "+00:00"))
        waiver_dt = (deadline_dt - timedelta(hours=24)).astimezone(__import__("zoneinfo").ZoneInfo("Europe/Copenhagen"))  # -24t waiver-regel, dansk tid (sommer/vinter automatisk)
        weekday = DA_WEEKDAYS[waiver_dt.weekday()]
        month = DA_MONTHS[waiver_dt.month - 1]
        deadline_line = f"GW{next_gw} waiver-deadline: {weekday} {waiver_dt.day}. {month} kl. {waiver_dt.strftime('%H:%M')} dansk tid"

    # Billede af ugens topscorer i hele ligaen (samme spiller som "Ugens bedste"-feltet)
    thumbnail_url = None
    if league_best:
        _, best_pid, _ = league_best
        by_id = {p["id"]: p for p in bootstrap["elements"]}
        best_player = by_id.get(best_pid)
        if best_player and best_player.get("photo"):
            photo_code = best_player["photo"].replace(".jpg", "")
            thumbnail_url = f"https://resources.premierleague.com/premierleague/photos/players/250x250/p{photo_code}.png"

    post_to_discord(gw, standings_lines, best_line, worst_line, bench_line, discipline_line, thumbnail_url, summary_text, point_gap, deadline_line, test_mode)

    # picks-history er et rent arkiv (ikke en duplikat-spærre som last_posted_event),
    # så den gemmes altid, også under test - jo før en gameweeks picks bliver frosset,
    # jo mindre risiko for at data allerede har nået at drifte.
    save_picks_history(picks_history)

    # -------- persist state --------
    if gw > 0 and not test_mode:
        state["last_posted_event"] = gw
        state["last_ranks"] = current_ranks
        save_state(state)
        print(f"GW{gw} postet og state gemt.")
    elif test_mode:
        print(f"Test-tilstand: besked postet, men state IKKE gemt (for ikke at blokere en ægte fremtidig post).")
    else:
        print("Test postet — league-state.json IKKE ændret (ingen rigtig gameweek).")


def call_gemini(context, roast_target=None, forced=False):
    roast_instruction = ""
    if roast_target and forced:
        roast_instruction = (
            f"\n\nSPECIELT FOR DENNE OMGANG: Dette er en testkørsel. Skriv HELE opsummeringen som "
            f"en 100% venskabelig roast af \"{roast_target}\" specifikt — ignorer hvem der reelt "
            f"performede bedst/dårligst i dataen, det er kun til sjov denne ene gang. Gå all-in på ham."
        )
    elif roast_target:
        roast_instruction = (
            f"\n\nSørg for at navngive og drille \"{roast_target}\" direkte et sted i teksten — "
            f"de ligger sidst i ligaen lige nu, så de skal kunne mærke det, men stadig kammeratligt."
        )

    prompt = (
        "Du skriver en opsummering af en gameweek i en lille Fantasy Premier League Draft-liga "
        "mellem venner, til at poste i Discord. Skriv på dansk.\n\n"
        "Formatering — det skal IKKE føles som én lang tekstmur:\n"
        "- Brug Discord-markdown: **fed** på navne og nøgletal.\n"
        "- Del op i korte afsnit/linjer med linjeskift mellem — aldrig én sammenhængende blok.\n"
        "- 180-200 ord i alt.\n"
        "- Gerne et par relevante emojis for tempo, ikke overdrevet.\n"
        "- Ingen overskrifter, ingen punktopstilling — bare korte, punchy afsnit.\n\n"
        "Indhold: Brug holdenes navne. Vær drillende og letsindig overfor dem der ligger dårligst "
        "eller performede dårligst denne uge — men hold det kammeratligt, ikke ondskabsfuldt.\n\n"
        "Fokusér den generelle PL-del på: skader og skade-opdateringer på spillere DE SELV ejer i "
        "ligaen (fra dataen herunder), samt hvem der reelt performede bedst i Premier League denne uge "
        "(kun spillerens egen præstation — ingen omtale af andre fantasy-hold, andre ligaer, eller "
        "hvor mange andre der ejer spilleren, det er irrelevant for os).\n"
        "Nævn IKKE transfers eller markedsrygter overhovedet.\n"
        "FAST REGEL: Hvis TOTTENHAM-REGEL i dataen viser at Spurs tabte eller spillede uafgjort denne "
        "uge, SKAL du altid inkludere et drillende sidespark til Tottenham et sted i teksten — det er "
        "en fast kammeratlig tradition i vores liga, uanset om nogen ejer Spurs-spillere eller ej. "
        "Hvis Spurs vandt eller ikke spillede, spring det over.\n"
        "Opfind ALDRIG noget som helst der ikke står i dataen herunder — ingen skader, ingen "
        "transfers/lejeaftaler/klubskifter, ingen kampresultater, ingen begrundelser for hvorfor en "
        "spiller scorede 0 point. Du kender IKKE hvorfor en spiller ikke leverede point (skade, "
        "rotation, bænk i den rigtige kamp, klubskifte - hvad som helst) medmindre det STÅR i dataen. "
        "Nævn kun de bare tal og navne hvis du ikke har en given forklaring - gæt eller opfind aldrig en. "
        "KONKRET EKSEMPEL på noget du IKKE må gøre: at skrive 'det hjælper ikke at han er lejet ud til "
        "en anden klub' eller lignende forklaring på en spillers 0 point, medmindre det ordret står i "
        "dataen — selvom du tror du kender til et klubskifte fra din egen viden, er det IKKE en del af "
        "denne ligas fiktive univers medmindre det er givet dig her. Brug ALDRIG egen baggrundsviden om "
        "spillere, kun det der eksplicit er skrevet i dataen."
        f"{roast_instruction}\n\n"
        f"Data:\n{context}"
    )
    return call_gemini_raw(prompt)


SUSPICIOUS_FABRICATION_WORDS = [
    "lejeaftale", "udlejet", "på leje", "på lån", "skiftet til", "solgt til",
    "købt af", "transfer til", "forlader klubben", "skiftede klub",
]


def contains_likely_fabrication(text):
    """
    Har konkret, gentagen erfaring med at Gemini opfinder plausible-lydende
    transfer/leje-detaljer om spillere ud fra egen (formentlig virkelighedsnær,
    men irrelevant i dette fiktive liga-univers) baggrundsviden, SELV efter
    eksplicitte instrukser om ikke at gøre det. Ren nøgleords-matching viste
    sig at være for skrøbelig - modellen fandt en formulering ("er lejet ud
    til Valencia") der ikke matchede nogen af ordene, selvom det var præcis
    samme opfundne detalje. Derfor et andet, mere robust lag: hele vores liga
    lever udelukkende i Premier League-universet, så ETHVERT nævnt klubnavn
    der ikke er en af vores 20 kendte PL-klubber er i sig selv mistænkeligt,
    uanset hvilken sætning det står i.
    """
    lower = text.lower()
    if any(word in lower for word in SUSPICIOUS_FABRICATION_WORDS):
        return True
    for club in FOREIGN_CLUB_WARNING_LIST:
        if club.lower() in lower:
            return True
    return False


# Kendte ikke-PL klubber Gemini har vist en tendens til at nævne uopfordret.
# Udvid listen hvis nye tilfælde dukker op - simplere og mere robust end at
# jagte hver eneste mulige sætningskonstruktion.
FOREIGN_CLUB_WARNING_LIST = ["Valencia", "Real Madrid", "Barcelona", "Bayern", "PSG", "Juventus", "Inter Milan", "AC Milan"]


def call_gemini_raw(prompt):
    """
    Delt lav-niveau Gemini-kalder, genbrugt af både call_gemini() (gameweek-
    opsummeringer) og run_season_kickoff(). Prøver primær model, og ved fejl én
    backup-model (fx hvis Google melder "high demand" på den primære) - fejler
    BEGGE, returneres None, ikke en synlig fejltekst, så den kaldende kode kan
    vælge at springe hele posten over i stedet for at sende en synligt
    "degraderet" besked ud til @everyone.
    """
    api_key = os.environ["GEMINI_API_KEY"]
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        # Sikkerhedsloft, ikke en stram grænse - alle prompts beder allerede om
        # korte svar (maks 40-150 ord), dette forhindrer bare et ude-af-kontrol
        # svar i at koste mere end nødvendigt hvis modellen ikke følger det.
        "generationConfig": {
            "maxOutputTokens": 2000,
            # Gemini 3-modellerne har "thinking" slået til som standard, hvilket
            # both koster ekstra (thinking-tokens tæller som output) OG risikerer
            # at lække interne ræsonnerings-fragmenter ind i selve svarteksten -
            # bekræftet direkte under test (rå talannoterede sætningsstumper i
            # outputtet). Vores opgave er simpel tekstgenerering uden behov for
            # dyb ræsonnering, så minimal thinking er både billigere og mere stabilt.
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }).encode("utf-8")

    for model in ("gemini-3.5-flash", "gemini-3.6-flash"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
                "User-Agent": "Mozilla/5.0 (compatible; drafthq-bot/1.0; +https://github.com/munksgaard91/drafthq)",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            if contains_likely_fabrication(text):
                print(f"Gemini-svar ({model}) indeholder formentlig opfundet transfer/leje-detalje, forkastet: {text[:200]}", file=sys.stderr)
                continue
            return text
        except Exception as e:
            print(f"Gemini-kald fejlede med model {model}:", e, file=sys.stderr)
            continue

    print("Begge Gemini-modeller fejlede eller leverede upålideligt indhold - springer denne post helt over.", file=sys.stderr)
    return None


def truncate_for_discord_field(lines, max_len=1000):
    """
    Discord tillader max 1024 tegn pr. felt-værdi - bekræftet årsag til en reel
    HTTP 400-fejl, da 'Waivers & trades siden sidst' voksede til 1929 tegn
    efter flere gameweeks' ophobede transaktioner. Klipper til de SENESTE
    linjer der kan være, og noterer hvor mange der blev udeladt, i stedet for
    at lade hele posten fejle stille.
    """
    if not lines:
        return "Ingen waivers eller trades siden sidst."
    full = "\n".join(lines)
    if len(full) <= max_len:
        return full
    kept = []
    total = 0
    for line in reversed(lines):  # behold de NYESTE, dropper ældre først
        if total + len(line) + 1 > max_len - 30:  # luft til "+X flere"-linjen
            break
        kept.insert(0, line)
        total += len(line) + 1
    omitted = len(lines) - len(kept)
    return "\n".join(kept) + f"\n*(+{omitted} flere, se historikken på siden)*"


def post_to_discord(gw, standings_lines, best_line, worst_line, bench_line, discipline_line, thumbnail_url, summary_text, point_gap, deadline_line, test_mode=False):
    webhook = os.environ["DISCORD_WEBHOOK_URL"]
    title = "⚽ Gameweek 0" if test_mode and gw == 0 else f"⚽ Gameweek {gw}"

    # Markdown-overskrifter (##) virker kun i description, IKKE i fields[].value (Discord-begrænsning) —
    # derfor bygges Stilling ind i description med tom linje over/under for luft, i stedet for som field.
    full_description = (
        f"{summary_text}\n\n"
        f"## Stilling\n"
        f"{chr(10).join(standings_lines) or '—'}"
    )

    embed = {
        "title": title,
        "description": full_description,
        "color": 2926465,
        "fields": [
            {"name": "🔥 Ugens bedste", "value": best_line, "inline": True},
            {"name": "🥶 Ugens værste", "value": worst_line, "inline": True},
        ],
        "footer": {"text": f"Pointforskel fra første til sidstepladsen: {point_gap} point\nData hentet fra FPL API, fejl kan forekomme"},
    }
    if thumbnail_url:
        embed["thumbnail"] = {"url": thumbnail_url}
    if bench_line:
        embed["fields"].append({"name": "🤥 Dyreste bænk", "value": bench_line, "inline": False})
    if discipline_line:
        embed["fields"].append({"name": "🟨 Ugens synder", "value": discipline_line, "inline": False})

    embed["fields"].append({"name": "\u200b", "value": "\u200b", "inline": False})  # luft-felt
    embed["fields"].append({
        "name": "⏰ Husk at lave trades/waivers og sæt holdet",
        "value": f"Deadline: **{deadline_line}**",
        "inline": False,
    })

    body = json.dumps({
        "username": "Update Bot",
        "content": "@everyone",
        "embeds": [embed],
        "allowed_mentions": {"parse": ["everyone"]},
    }).encode("utf-8")

    if os.environ.get("DRY_RUN", "").lower() == "true":
        print("=== DRY_RUN: intet sendt til Discord, dette er hvad der VILLE være sendt ===")
        print(json.dumps(json.loads(body), ensure_ascii=False, indent=2))
        print("=== DRY_RUN slut ===")
        return

    req = urllib.request.Request(
        webhook,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; drafthq-bot/1.0; +https://github.com/munksgaard91/drafthq)",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        print("Discord response:", resp.status)


if __name__ == "__main__":
    try:
        main()
    except (urllib.error.URLError, TimeoutError) as e:
        # Temporary FPL/network trouble: next hourly run retries; state is untouched.
        print(f"FPL API unavailable, skipping this run: {e!r}", file=sys.stderr)
        sys.exit(0)
