"""Check the watchlist's Coles prices and post good deals and new highs to a Discord channel.

    coles-scraper add <name|link>   track a product (by name searches Coles)
    coles-scraper remove [number]   stop tracking one (asks which without a number)
    coles-scraper list              tracked products and their current prices
    coles-scraper store [suburb]    show or change the store
    coles-scraper check             check prices now (same as: python sync.py)

    watchlist.json       {"store": "584", "products": [329607, "<product link>"]}
    .env                 DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
    COLES_SYNC_JITTER    wait a random 0..N seconds before checking (default 0)

The last snapshot is kept in output/coles_prices.json. It is only replaced once
any alert has been delivered, so a failed run is picked up by the next one.

output/price_history.csv gets one row per product per day. Two price events are
posted. A good deal: at least 15% below the usual price, which is the median of the
days the product was not on special over the last six months, or the shop's "was"
price until such a day has been seen. A new high: a regular (non-special) price
above every one recorded before. The deal rules follow
github.com/plentysoftware/Restock.
"""
import csv
import json
import os
import random
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import config as coles_config
from coles import refs
from coles.fetch import ColesBlocked, ColesNotFound, ColesUpstreamError
from coles.products import bulk as coles_bulk
from coles.products import search as coles_search
from coles.stores import search as coles_stores

ROOT = Path(__file__).parent
WATCHLIST = ROOT / "watchlist.json"
SNAPSHOT = ROOT / "output" / "coles_prices.json"
DISCORD_LIMIT = 2000       # characters in a plain message
CARDS_PER_MESSAGE = 10     # Discord's limits for embeds
CARD_TEXT_LIMIT = 6000
USAGE = """usage: coles-scraper <command>
  add <name|link>     track a product
  remove [number]     stop tracking one (asks which without a number)
  list                show tracked products and current prices
  store [suburb]      show or change your store
  check               check prices now and alert Discord"""
COLORS = {"Great deal": 0x1E8E3E, "Good deal": 0x57C785, "New highest price": 0xE01A22}
HISTORY_DAYS = 183
GOOD_DEAL = 0.15
GREAT_DEAL = 0.30
HISTORY_FIELDS = ("date", "store_id", "id", "name", "price", "was_price", "is_on_special", "day_high")


def start_delay():
    """Random wait in seconds, 0..COLES_SYNC_JITTER, so scheduled runs don't hit Coles on the dot."""
    return random.randint(0, int(os.environ.get("COLES_SYNC_JITTER") or 0))


def webhook_url():
    url = os.environ.get("DISCORD_WEBHOOK_URL")
    env = ROOT / ".env"
    if not url and env.exists():
        for line in env.read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "DISCORD_WEBHOOK_URL":
                url = value.strip().strip("\"'")
    if not url:
        raise RuntimeError("set DISCORD_WEBHOOK_URL in .env")
    return url


def post_discord(message):
    """Send plain text, or a payload of cards ({"embeds": [...]})."""
    from curl_cffi import requests
    body = {"content": message} if isinstance(message, str) else message
    response = requests.post(
        webhook_url(), params={"wait": "true"}, timeout=30,
        json={**body, "username": "Coles Prices", "allowed_mentions": {"parse": []}})
    if response.status_code >= 300:
        # not raise_for_status(): its message contains the secret webhook URL
        raise RuntimeError(f"Discord webhook answered {response.status_code}")


def card_length(embed):
    """The characters Discord counts towards its per-message limit."""
    texts = [embed.get("title", ""), embed.get("description", ""),
             embed.get("author", {}).get("name", ""), embed.get("footer", {}).get("text", "")]
    texts += [part for field in embed.get("fields", []) for part in (field["name"], field["value"])]
    return sum(map(len, texts))


def batch_cards(cards):
    """Group cards into as few webhook messages as Discord's limits allow."""
    batches, size = [], 0
    for card in cards:
        length = card_length(card)
        if (not batches or len(batches[-1]) == CARDS_PER_MESSAGE
                or size + length > CARD_TEXT_LIMIT):
            batches.append([])
            size = 0
        batches[-1].append(card)
        size += length
    return [{"embeds": batch} for batch in batches]


def row(card, previous):
    pricing = card.get("pricing") or {}
    return {
        **{k: card.get(k) for k in ("id", "name", "brand", "size", "link", "image", "is_available")},
        **{k: pricing.get(k) for k in ("price", "was_price", "is_on_special", "offer_description")},
        "unit_price": (pricing.get("unit_price") or {}).get("label"),
        # survives gaps where Coles has no price, so the next one is still compared
        "last_price": pricing.get("price") or previous.get("last_price"),
    }


def read_history(path):
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def record_history(path, rows, store_id, items, today):
    """Keep the last price per product per day, plus the day's highest regular price."""
    by_day = {(r["date"], r["store_id"], r["id"]): r for r in rows}
    for item in items:
        if item["price"] is None:
            continue
        entry = {**{k: item.get(k) for k in HISTORY_FIELDS},
                 "date": today.isoformat(), "store_id": store_id, "id": str(item["id"])}
        key = entry["date"], store_id, entry["id"]
        seen = [float(by_day.get(key, {}).get("day_high") or 0),
                0 if item["is_on_special"] else item["price"]]
        entry["day_high"] = max(seen) or None
        by_day[key] = entry
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, HISTORY_FIELDS)
        writer.writeheader()
        writer.writerows(by_day.values())
    os.replace(tmp, path)


def usual_price(rows, store_id, product_id, today):
    """Median price of earlier, non-special days in the window; None without any."""
    since = today - timedelta(days=HISTORY_DAYS)
    prices = [float(r["price"]) for r in rows
              if r["store_id"] == store_id and r["id"] == str(product_id)
              and r["is_on_special"] != "True"
              and since <= date.fromisoformat(r["date"]) < today]
    return statistics.median(prices) if prices else None


def previous_high(rows, store_id, product_id):
    """Highest regular price ever recorded, or the highest "was" price if only specials were seen."""
    mine = [r for r in rows if r["store_id"] == store_id and r["id"] == str(product_id)]
    regular = [float(r["day_high"]) for r in mine if r["day_high"]]
    return max(regular or [float(r["was_price"]) for r in mine if r["was_price"]], default=None)


def find_deal(item, usual):
    """(label, percent off, reference price, what it is) for a good deal, else None."""
    price, reference = item["price"], usual or item["was_price"]
    if price is None or not reference:
        return None
    discount = 1 - price / reference
    if discount < GOOD_DEAL - 1e-9:
        return None
    label = "Great deal" if discount >= GREAT_DEAL - 1e-9 else "Good deal"
    return label, round(discount * 100), reference, "Usual price" if usual else "Coles was price"


def alert_card(item, previous, deal, high):
    """A Discord card for a new high or a newly found deal, else None."""
    new, old = item["price"], previous.get("last_price")
    if new is not None and high is not None and new > high and not item["is_on_special"]:
        label = "New highest price"
        heading = f"\U0001F4C8 {label} \u00B7 up {round((new / high - 1) * 100)}%"
        compare = [("Previous high", f"${high:.2f}"), ("Up", f"${new - high:.2f}")]
    elif deal and previous.get("deal_price") != new:
        label, percent, reference, basis = deal
        heading = f"\U0001F525 {label} \u00B7 {percent}% off"
        compare = [(basis, f"~~${reference:.2f}~~"), ("You save", f"${reference - new:.2f}")]
    else:
        return None

    embed = {
        "author": {"name": heading},
        "title": full_name(item)[:256],
        "url": item["link"],
        "color": COLORS[label],
        "fields": [{"name": name, "value": value, "inline": True}
                   for name, value in [("Now", f"**${new:.2f}**"), *compare]],
    }
    last = f"last check ${old:.2f}" if old is not None and old != new else None
    footer = " \u00B7 ".join(filter(None, (item["unit_price"], last)))
    if footer:
        embed["footer"] = {"text": footer}
    if item["image"]:
        embed["thumbnail"] = {"url": item["image"]}
    return embed


def load_watchlist(path):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else {"products": []}


def save_watchlist(path, config):
    Path(path).write_text(json.dumps(config, indent=2) + "\n")


def product_id(entry):
    """A watchlist entry (id or link) as the numeric product id."""
    return int(refs.resolve_product(str(entry)))


def full_name(item):
    return " ".join(filter(None, (item.get("brand"), item.get("name"), item.get("size"))))


def run(watchlist, out, notify=post_discord, bulk=coles_bulk, today=None):
    config = load_watchlist(watchlist)
    ids = list(dict.fromkeys(str(refs.resolve_product(str(p))) for p in config.get("products", [])))
    if not ids:
        raise ValueError(f"no products in {watchlist}")
    result = bulk(ids, store=config.get("store"))
    if not result["products"]:
        raise RuntimeError("Coles returned none of the watchlist products")

    out = Path(out)
    last = json.loads(out.read_text()) if out.exists() else {}
    # prices are per store, so a snapshot of another store is no baseline
    known = ({item["id"]: item for item in last["products"]}
             if last.get("store_id") == result["store_id"] else {})

    items = [row(card, known.get(card["id"], {})) for card in result["products"]]
    today = today or date.today()  # local day, so one Australian day is one row
    out.parent.mkdir(parents=True, exist_ok=True)
    history_path = out.with_name("price_history.csv")
    history = read_history(history_path)

    cards = []
    for item in items:
        previous = known.get(item["id"], {})
        deal = find_deal(item, usual_price(history, result["store_id"], item["id"], today))
        high = previous_high(history, result["store_id"], item["id"])
        cards.append(alert_card(item, previous, deal, high))
        # remembered so one deal is announced once; a missing price does not end it
        if item["price"] is None:
            item["deal_price"] = previous.get("deal_price")
        else:
            item["deal_price"] = item["price"] if deal else None
    for message in batch_cards([card for card in cards if card]):
        notify(message)
    # only after delivery, or a retried run would find the new high already recorded
    record_history(history_path, history, result["store_id"], items, today)

    missing = [{**known[i], "price": None} for i in result["not_found_ids"] if i in known]
    snapshot = {
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "store_id": result["store_id"],
        "not_found_ids": result["not_found_ids"],
        "products": items + missing,
    }
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2))
    os.replace(tmp, out)
    return snapshot


def pick(query, store, search, ask):
    """Search by name and let the user choose; None when nothing is chosen."""
    try:
        found = search(query, store=store)["products"][:10]
    except ColesBlocked:
        sys.exit("Coles blocked the search. Find the item on coles.com.au and paste the product link:\n"
                 '  coles-scraper add "https://www.coles.com.au/product/..."')
    for number, card in enumerate(found, 1):
        price = (card.get("pricing") or {}).get("price")
        shown = f"${price:.2f}" if price is not None else "no price"
        print(f"{number:>2}. {card['brand']} {card['name']} {card['size']}  {shown}")
    choice = ask("number to add (Enter to cancel): ").strip() if found else ""
    if choice.isdigit() and 1 <= int(choice) <= len(found):
        return found[int(choice) - 1]["id"]
    return None


def add(query, watchlist=WATCHLIST, search=coles_search, ask=input, bulk=coles_bulk):
    config = load_watchlist(watchlist)
    store = config.get("store")
    if not store:
        print(f"No store set, so this uses store {coles_config.COLES_DEFAULT_STORE_ID}."
              " Change it with: coles-scraper store <suburb>")
    try:
        chosen = product_id(query)
    except ValueError:  # not an id or link, so a name
        chosen = pick(query, store, search, ask)
    else:
        found = bulk([str(chosen)], store=store)["products"]
        if found:
            print(full_name(found[0]))
        else:
            chosen = None
    if chosen is None:
        print("nothing added")
        return
    if chosen not in {product_id(entry) for entry in config["products"]}:
        config["products"].append(chosen)
        save_watchlist(watchlist, config)
    print(f"{chosen} is on the watchlist")


def last_checked(snapshot):
    """Products of the last check, by id."""
    path = Path(snapshot)
    return {item["id"]: item for item in json.loads(path.read_text())["products"]} if path.exists() else {}


def describe(pid, item):
    price = item.get("price")
    shown = f"${price:.2f}" if price is not None else "no price"
    special = " (special)" if price is not None and item.get("is_on_special") else ""
    return f"{full_name(item) or 'unknown product'}  {shown}{special}  [{pid}]"


def list_items(watchlist=WATCHLIST, snapshot=SNAPSHOT, bulk=coles_bulk):
    config = load_watchlist(watchlist)
    ids = [product_id(entry) for entry in config["products"]]
    if not ids:
        print("the watchlist is empty. Add something with: coles-scraper add <name|link>")
        return
    try:
        cards = bulk([str(pid) for pid in ids], store=config.get("store"))["products"]
        items = {card["id"]: row(card, {}) for card in cards}
    except ColesUpstreamError:
        print("couldn't reach Coles; showing prices from the last check")
        items = last_checked(snapshot)
    for number, pid in enumerate(ids, 1):
        print(f"{number:>2}. {describe(pid, items.get(pid, {}))}")


def remove(what=None, watchlist=WATCHLIST, snapshot=SNAPSHOT, bulk=coles_bulk, ask=input):
    """`what`: the number shown by `list`, a product id or a product link."""
    config = load_watchlist(watchlist)
    ids = [product_id(entry) for entry in config["products"]]
    if what is None:
        list_items(watchlist, snapshot, bulk)
        what = ask("number to remove (Enter to cancel): ").strip() if ids else ""
    chosen = None
    if what.isdigit() and len(what) < 4:  # product ids have at least 4 digits
        if 1 <= int(what) <= len(ids):
            chosen = ids[int(what) - 1]
    elif what:
        try:
            chosen = product_id(what)
        except ValueError:
            pass
    if chosen not in ids:
        print("nothing removed")
        return
    config["products"] = [entry for entry, pid in zip(config["products"], ids) if pid != chosen]
    save_watchlist(watchlist, config)
    print(f"removed {full_name(last_checked(snapshot).get(chosen, {})) or chosen}")


def choose_store(location=None, watchlist=WATCHLIST, search=coles_stores, ask=input):
    config = load_watchlist(watchlist)
    if not location:
        print(f"store: {config.get('store') or coles_config.COLES_DEFAULT_STORE_ID}."
              " Change it with: coles-scraper store <suburb or postcode>")
        return
    found = search(location, limit=10)["stores"]
    for number, shop in enumerate(found, 1):
        print(f"{number:>2}. {shop['name']}, {shop['address']['suburb']}")
    choice = ask("number to use (Enter to cancel): ").strip() if found else ""
    if not choice.isdigit() or not 1 <= int(choice) <= len(found):
        print("store unchanged")
        return
    config["store"] = str(found[int(choice) - 1]["id"])
    save_watchlist(watchlist, config)
    print(f"prices now come from {found[int(choice) - 1]['name']}")


def check():
    webhook_url()  # fail before touching Coles if alerts can't be sent
    time.sleep(start_delay())
    try:
        snapshot = run(WATCHLIST, SNAPSHOT)
    except Exception as e:
        post_discord(f"\u26A0\uFE0F Coles price check failed: {type(e).__name__}: {e}"[:DISCORD_LIMIT])
        raise
    print(f"{snapshot['scraped_at']} checked {len(snapshot['products'])} products"
          f" (not found: {snapshot['not_found_ids']})")


def main(argv):
    command, rest = (argv[0], argv[1:]) if argv else ("check", [])
    text = " ".join(rest)
    if command in ("help", "-h", "--help"):
        print(USAGE)
        return
    try:
        if command == "check" and not rest:
            check()
        elif command == "list" and not rest:
            list_items()
        elif command == "add" and rest:
            add(text)
        elif command == "remove":
            remove(text or None)
        elif command == "store":
            choose_store(text or None)
        else:
            sys.exit(USAGE)
    except (ColesUpstreamError, ColesNotFound) as e:
        sys.exit(f"Coles request failed: {e}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\ncancelled")


if __name__ == "__main__":
    main(sys.argv[1:])
