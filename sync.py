"""Check the watchlist's Coles prices and post changes to a Discord channel.

    python sync.py                  check now
    python sync.py add "tim tams"   search Coles and add a product to the watchlist
    python sync.py add <link|id>    add a product without searching

    watchlist.json       {"store": "584", "products": [329607, "<product link>"]}
    .env                 DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
    COLES_SYNC_JITTER    wait a random 0..N seconds before checking (default 0)

The last snapshot is kept in output/coles_prices.json. It is only replaced once
any alert has been delivered, so a failed run is picked up by the next one.

output/price_history.csv gets one row per product per day. A "good deal" is a price
at least 15% below the usual one: the median of the days the product was not on
special over the last six months, or the shop's "was" price until such a day has
been seen. The rules follow github.com/plentysoftware/Restock.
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

from coles import refs
from coles.fetch import ColesBlocked
from coles.products import bulk as coles_bulk
from coles.products import search as coles_search

ROOT = Path(__file__).parent
WATCHLIST = ROOT / "watchlist.json"
SNAPSHOT = ROOT / "output" / "coles_prices.json"
DISCORD_LIMIT = 2000
HISTORY_DAYS = 183
GOOD_DEAL = 0.15
GREAT_DEAL = 0.30
HISTORY_FIELDS = ("date", "store_id", "id", "name", "price", "was_price", "is_on_special")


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
    from curl_cffi import requests
    response = requests.post(
        webhook_url(), params={"wait": "true"}, timeout=30,
        json={"content": message, "username": "Coles Prices", "allowed_mentions": {"parse": []}})
    if response.status_code >= 300:
        # not raise_for_status(): its message contains the secret webhook URL
        raise RuntimeError(f"Discord webhook answered {response.status_code}")


def split_message(lines):
    chunks = []
    for line in lines:
        line = line[:DISCORD_LIMIT]
        if chunks and len(chunks[-1]) + 1 + len(line) <= DISCORD_LIMIT:
            chunks[-1] += "\n" + line
        else:
            chunks.append(line)
    return chunks


def row(card, previous):
    pricing = card.get("pricing") or {}
    return {
        **{k: card.get(k) for k in ("id", "name", "brand", "size", "link", "is_available")},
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
    """Keep the last price seen per product per day; return all rows."""
    by_day = {(r["date"], r["store_id"], r["id"]): r for r in rows}
    for item in items:
        if item["price"] is None:
            continue
        entry = {**{k: item.get(k) for k in HISTORY_FIELDS},
                 "date": today.isoformat(), "store_id": store_id, "id": str(item["id"])}
        by_day[entry["date"], store_id, entry["id"]] = entry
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


def find_deal(item, usual):
    """(label, description) when the price is well below usual, else None."""
    price, reference = item["price"], usual or item["was_price"]
    if price is None or not reference:
        return None
    discount = 1 - price / reference
    if discount < GOOD_DEAL - 1e-9:
        return None
    label = "Great deal" if discount >= GREAT_DEAL - 1e-9 else "Good deal"
    basis = "usual" if usual else "the shop's was price"
    return label, f"${price:.2f}, {round(discount * 100)}% below {basis} ${reference:.2f}"


def alert_line(item, previous, deal):
    """One Discord entry: a newly found deal, else a price change, else None."""
    new, old = item["price"], previous.get("last_price")
    if new is None:
        return None
    change = f"${old:.2f} -> ${new:.2f}" if old is not None and new != old else ""
    name = " ".join(filter(None, (item["brand"], item["name"], item["size"])))
    if deal and previous.get("deal_price") != new:
        label, description = deal
        head = f"\U0001F525 {label}: {name}: {description}" + (f" ({change})" if change else "")
    elif change:
        arrow = "\U0001F53B" if new < old else "\U0001F53A"
        special = " (special)" if item["is_on_special"] else ""
        head = f"{arrow} {name}: {change}{special}"
    else:
        return None
    return f"{head}\n<{item['link']}>"


def load_watchlist(path):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else {"products": []}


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
    record_history(history_path, history, result["store_id"], items, today)

    lines = []
    for item in items:
        previous = known.get(item["id"], {})
        deal = find_deal(item, usual_price(history, result["store_id"], item["id"], today))
        lines.append(alert_line(item, previous, deal))
        # remembered so one deal is announced once; a missing price does not end it
        if item["price"] is None:
            item["deal_price"] = previous.get("deal_price")
        else:
            item["deal_price"] = item["price"] if deal else None
    for message in split_message([line for line in lines if line]):
        notify(message)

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
                 '  python sync.py add "https://www.coles.com.au/product/..."')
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
    try:
        product_id = int(refs.resolve_product(query))
    except ValueError:  # not an id or link, so a name
        product_id = pick(query, store, search, ask)
    else:
        found = bulk([str(product_id)], store=store)["products"]
        if found:
            print(f"{found[0]['brand']} {found[0]['name']} {found[0]['size']}")
        else:
            product_id = None
    if product_id is None:
        print("nothing added")
        return
    known = {str(refs.resolve_product(str(p))) for p in config["products"]}
    if str(product_id) not in known:
        config["products"].append(product_id)
        Path(watchlist).write_text(json.dumps(config, indent=2) + "\n")
    print(f"{product_id} is on the watchlist")


def main(argv):
    if argv[:1] == ["add"] and len(argv) > 1:
        return add(" ".join(argv[1:]))
    if argv:
        sys.exit('usage: python sync.py [add "search words"]')
    webhook_url()  # fail before touching Coles if alerts can't be sent
    time.sleep(start_delay())
    try:
        snapshot = run(WATCHLIST, SNAPSHOT)
    except Exception as e:
        post_discord(f"\u26A0\uFE0F Coles price check failed: {type(e).__name__}: {e}"[:DISCORD_LIMIT])
        raise
    print(f"{snapshot['scraped_at']} checked {len(snapshot['products'])} products"
          f" (not found: {snapshot['not_found_ids']})")


if __name__ == "__main__":
    main(sys.argv[1:])
