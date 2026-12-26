import csv
import json
import subprocess
from datetime import date, timedelta
from pathlib import Path

import pytest

import sync
from coles.fetch import ColesBlocked


def card(pid, price=6.0, was=None):
    return {"id": pid, "name": "Tim Tam", "brand": "Arnott's", "size": "200g", "link": "l",
            "is_available": True, "image": "https://img/x.jpg",
            "pricing": {"price": price, "was_price": was, "is_on_special": was is not None,
                        "unit_price": {"label": "$3.00/ 100g"}, "offer_description": None}}


def fake_bulk(*cards, missing=()):
    def bulk(products, store=None):
        return {"store_id": store or "584", "products": list(cards), "not_found_ids": list(missing)}
    return bulk


@pytest.fixture
def paths(tmp_path):
    watchlist = tmp_path / "watchlist.json"
    watchlist.write_text(json.dumps({"store": "584", "products": [329607]}))
    return watchlist, tmp_path / "out" / "coles_prices.json"


def test_writes_flat_price_snapshot(paths):
    watchlist, out = paths
    sync.run(watchlist, out, notify=[].append, bulk=fake_bulk(card(329607, was=8.0), missing=[1]))
    data = json.loads(out.read_text())
    assert data["scraped_at"].endswith("+00:00")
    assert data["store_id"] == "584"
    assert data["not_found_ids"] == [1]
    assert data["products"][0]["price"] == 6.0
    assert data["products"][0]["was_price"] == 8.0
    assert data["products"][0]["unit_price"] == "$3.00/ 100g"


def test_product_without_price_has_null_price(paths):
    watchlist, out = paths
    sync.run(watchlist, out, notify=[].append, bulk=fake_bulk({**card(329607), "pricing": None}))
    assert json.loads(out.read_text())["products"][0]["price"] is None


def test_links_are_resolved_to_ids(paths):
    watchlist, out = paths
    watchlist.write_text(json.dumps({"products": [
        "https://www.coles.com.au/product/arnott-s-tim-tam-200g-329607", "329607"]}))
    seen = []

    def bulk(products, store=None):
        seen.extend(products)
        return fake_bulk(card(329607))(products, store)

    sync.run(watchlist, out, notify=[].append, bulk=bulk)
    assert seen == ["329607"]


def test_empty_result_keeps_last_good_file(paths):
    watchlist, out = paths
    out.parent.mkdir()
    out.write_text("old")
    with pytest.raises(RuntimeError):
        sync.run(watchlist, out, notify=[].append, bulk=fake_bulk(missing=[329607]))
    assert out.read_text() == "old"


def test_empty_watchlist_is_an_error(paths):
    watchlist, out = paths
    watchlist.write_text(json.dumps({"products": []}))
    with pytest.raises(ValueError):
        sync.run(watchlist, out, notify=[].append, bulk=fake_bulk())


def test_start_delay_stays_within_the_window(monkeypatch):
    monkeypatch.setenv("COLES_SYNC_JITTER", "3600")
    delays = [sync.start_delay() for _ in range(200)]
    assert all(0 <= d <= 3600 for d in delays)
    assert len(set(delays)) > 1


def test_no_start_delay_by_default(monkeypatch):
    monkeypatch.delenv("COLES_SYNC_JITTER", raising=False)
    assert sync.start_delay() == 0


def flat(message):
    """A Discord card message as plain lines, markdown removed."""
    lines = []
    for embed in message["embeds"]:
        lines += [embed["author"]["name"], embed["title"]]
        lines += [f"{f['name']}: {f['value']}" for f in embed["fields"]]
        lines.append(embed.get("footer", {}).get("text", ""))
    return "\n".join(lines).replace("**", "").replace("~~", "")


def check(paths, *cards, missing=()):
    """One sync run; returns the Discord messages it sent."""
    sent = []
    sync.run(*paths, notify=sent.append, bulk=fake_bulk(*cards, missing=missing))
    return sent


def test_no_alert_on_first_run_or_unchanged_price(paths):
    assert check(paths, card(329607)) == []
    assert check(paths, card(329607)) == []


def test_price_changes_that_are_not_deals_are_silent(paths):
    check(paths, card(329607, 6.0))
    assert check(paths, card(329607, 5.5)) == []  # small drop
    assert check(paths, card(329607, 6.0)) == []  # back up, not above the old high


@pytest.mark.parametrize("gap", [
    dict(cards=[{**card(329607), "pricing": None}]),
    dict(cards=[card(111111)], missing=[329607]),
])
def test_price_is_remembered_while_product_is_unavailable(paths, gap):
    paths[0].write_text(json.dumps({"products": [329607, 111111]}))
    check(paths, card(329607, 6.0), card(111111))
    assert check(paths, *gap["cards"], missing=gap.get("missing", ())) == []
    [message] = check(paths, card(329607, 4.0, was=6.0), card(111111))
    assert "Now: $4.00" in flat(message) and "last check $6.00" in flat(message)


def test_failed_alert_is_retried_next_run(paths):
    check(paths, card(329607, 6.0))

    def down(message):
        raise OSError("discord down")

    with pytest.raises(OSError):
        sync.run(*paths, notify=down, bulk=fake_bulk(card(329607, 4.0, was=6.0)))
    assert len(check(paths, card(329607, 4.0, was=6.0))) == 1


def test_cards_are_batched_within_discord_limits():
    small = [{"title": "x"}] * 23
    assert [len(m["embeds"]) for m in sync.batch_cards(small)] == [10, 10, 3]
    big = [{"title": "t" * 200, "fields": [{"name": "n", "value": "v" * 1000}]}] * 7
    assert [len(m["embeds"]) for m in sync.batch_cards(big)] == [4, 3]
    assert sync.batch_cards([]) == []


def test_add_appends_chosen_search_result(tmp_path):
    watchlist = tmp_path / "watchlist.json"
    def search(query, store=None):
        return {"products": [card(111111), card(222222)]}
    sync.add("tim tams", watchlist, search=search, ask=lambda prompt: "2")
    sync.add("tim tams", watchlist, search=search, ask=lambda prompt: "2")
    assert json.loads(watchlist.read_text())["products"] == [222222]


def test_add_with_blank_choice_changes_nothing(tmp_path):
    watchlist = tmp_path / "watchlist.json"
    sync.add("tim tams", watchlist, search=lambda q, store=None: {"products": [card(111111)]},
             ask=lambda prompt: "")
    assert not watchlist.exists()


def no_search(query, store=None):
    raise AssertionError("search must not be used for a link")


def test_add_by_link_does_not_search(tmp_path):
    watchlist = tmp_path / "watchlist.json"
    sync.add("https://www.coles.com.au/product/arnott-s-tim-tam-200g-329607", watchlist,
             search=no_search, bulk=fake_bulk(card(329607)))
    assert json.loads(watchlist.read_text())["products"] == [329607]


def test_add_by_unknown_id_changes_nothing(tmp_path):
    watchlist = tmp_path / "watchlist.json"
    sync.add("999999", watchlist, search=no_search, bulk=fake_bulk(missing=[999999]))
    assert not watchlist.exists()


def test_add_explains_when_search_is_blocked(tmp_path):
    def blocked(query, store=None):
        raise ColesBlocked("Incapsula challenge (HTTP 403)")

    with pytest.raises(SystemExit, match="paste the product link"):
        sync.add("tim tams", tmp_path / "watchlist.json", search=blocked)


START = date(2026, 1, 1)


def day(paths, number, price, was=None, store="584"):
    """One sync run on day `number`; returns the Discord text it sent."""
    sent = []

    result = {"store_id": store, "not_found_ids": [], "products": [card(329607, price, was)]}
    sync.run(*paths, notify=sent.append, bulk=lambda products, store=None: result,
             today=START + timedelta(days=number))
    return "\n".join(flat(message) for message in sent)


def history(paths):
    with open(paths[1].with_name("price_history.csv"), newline="") as f:
        return list(csv.DictReader(f))


def test_history_keeps_one_row_per_day(paths):
    day(paths, 0, 6.0)
    day(paths, 0, 5.8)
    day(paths, 1, 5.8)
    assert [(r["date"], r["id"], r["price"]) for r in history(paths)] == [
        ("2026-01-01", "329607", "5.8"), ("2026-01-02", "329607", "5.8")]


def test_history_skips_a_missing_price(paths):
    day(paths, 0, 6.0)
    day(paths, 1, None)
    assert len(history(paths)) == 1


@pytest.mark.parametrize("price, label, percent", [(4.5, "Good deal", 25), (3.0, "Great deal", 50)])
def test_alerts_when_price_is_well_below_usual(paths, price, label, percent):
    for number in range(5):
        day(paths, number, 6.0)
    message = day(paths, 5, price, was=6.0)
    assert f"{label} · {percent}% off" in message
    assert f"Now: ${price:.2f}\nUsual price: $6.00\nYou save: ${6 - price:.2f}" in message
    assert "last check $6.00" in message
    assert message.count("Tim Tam") == 1


def test_usual_price_ignores_days_on_special(paths):
    day(paths, 0, 6.0)
    for number in range(1, 10):
        day(paths, number, 3.0, was=6.0)
    day(paths, 10, 6.0)
    assert "Usual price: $6.00" in day(paths, 11, 3.0, was=6.0)


def test_special_at_the_usual_price_is_not_a_deal(paths):
    day(paths, 0, 6.0)
    assert day(paths, 1, 6.0, was=9.0) == ""


def test_first_sight_of_a_special_is_judged_by_the_was_price(paths):
    message = day(paths, 0, 4.0, was=8.0)
    assert "Great deal · 50% off" in message and "Coles was price: $8.00" in message


def test_deal_is_announced_once_until_it_ends(paths):
    day(paths, 0, 6.0)
    assert "deal" in day(paths, 1, 4.0, was=6.0)
    assert day(paths, 2, 4.0, was=6.0) == ""
    assert day(paths, 3, None) == ""
    assert day(paths, 4, 4.0, was=6.0) == ""
    day(paths, 5, 6.0)
    assert "deal" in day(paths, 6, 4.0, was=6.0)


def test_history_older_than_the_window_is_ignored(paths):
    day(paths, 0, 12.0)
    day(paths, 200, 6.0)
    assert "Usual price: $6.00" in day(paths, 201, 4.5, was=6.0)


def test_history_of_another_store_is_ignored(paths):
    day(paths, 0, 12.0, store="716")
    day(paths, 1, 6.0)
    assert "Usual price: $6.00" in day(paths, 2, 4.5, was=6.0)


def test_alerts_once_when_the_regular_price_is_the_highest_yet(paths):
    day(paths, 0, 6.0)
    message = day(paths, 1, 7.0)
    assert "New highest price" in message and "Now: $7.00\nPrevious high: $6.00\nUp: $1.00" in message
    assert day(paths, 1, 7.0) == ""  # same day, second run
    assert day(paths, 2, 7.0) == ""
    day(paths, 3, 6.0)
    assert day(paths, 4, 7.0) == ""  # matching the high is not a new one
    assert "Now: $8.00\nPrevious high: $7.00" in day(paths, 5, 8.0)


def test_a_rise_later_the_same_day_is_a_new_high(paths):
    day(paths, 0, 6.0)
    assert "Previous high: $6.00" in day(paths, 0, 7.0)


def test_a_special_ending_is_not_a_new_high(paths):
    day(paths, 0, 4.5, was=6.0)
    assert day(paths, 1, 6.0) == ""
    assert "Previous high: $6.00" in day(paths, 2, 6.5)


def test_a_special_price_is_never_a_new_high(paths):
    day(paths, 0, 6.0)
    assert day(paths, 1, 7.0, was=7.5) == ""


def test_the_highest_price_looks_at_all_history(paths):
    day(paths, 0, 8.0)
    day(paths, 200, 6.0)
    assert day(paths, 201, 7.0) == ""


def test_another_store_does_not_set_the_high(paths):
    day(paths, 0, 3.0, store="716")
    assert day(paths, 1, 6.0) == ""


def test_new_high_is_retried_after_a_failed_alert(paths):
    day(paths, 0, 6.0)

    def down(message):
        raise OSError("discord down")

    result = {"store_id": "584", "not_found_ids": [], "products": [card(329607, 7.0)]}
    with pytest.raises(OSError):
        sync.run(*paths, notify=down, bulk=lambda products, store=None: result,
                 today=START + timedelta(days=1))
    assert "Previous high: $6.00" in day(paths, 2, 7.0)


def test_a_special_later_in_the_day_does_not_erase_the_days_high(paths):
    day(paths, 0, 6.0)
    day(paths, 0, 4.5, was=9.0)
    assert "Previous high: $6.00" in day(paths, 1, 7.0)


def test_card_links_to_the_product_and_shows_its_photo(paths):
    sent = []
    sync.run(*paths, notify=sent.append, bulk=fake_bulk(card(329607, 4.0, was=8.0)))
    [embed] = sent[0]["embeds"]
    assert embed["url"] == "l"
    assert embed["title"] == "Arnott's Tim Tam 200g"
    assert embed["thumbnail"] == {"url": "https://img/x.jpg"}
    assert embed["footer"]["text"] == "$3.00/ 100g"


@pytest.mark.parametrize("message, body", [("plain warning", {"content": "plain warning"}),
                                           ({"embeds": [{"title": "x"}]}, {"embeds": [{"title": "x"}]})])
def test_post_discord_sends_text_or_cards(monkeypatch, message, body):
    from curl_cffi import requests
    posted = {}

    def post(url, **kwargs):
        posted.update(kwargs["json"])
        return type("Response", (), {"status_code": 200})()

    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.invalid/hook")
    monkeypatch.setattr(requests, "post", post)
    sync.post_discord(message)
    assert {k: posted[k] for k in body} == body
    assert posted["username"] == "Coles Prices"


# ---- command line --------------------------------------------------------------------

def named(pid, name, price=6.0):
    return {**card(pid, price), "name": name}


@pytest.fixture
def two_items(tmp_path):
    watchlist = tmp_path / "watchlist.json"
    watchlist.write_text(json.dumps({"store": "1001", "products": [
        329607, "https://www.coles.com.au/product/milk-3l-8150288"]}))
    return watchlist, tmp_path / "coles_prices.json"


shelf = fake_bulk(named(329607, "Tim Tam", 4.5), named(8150288, "Milk", 4.0))


def offline(products, store=None):
    raise ColesBlocked("Incapsula challenge (HTTP 403)")


def tracked(watchlist):
    return json.loads(watchlist.read_text())["products"]


def test_list_shows_numbered_names_and_prices(two_items, capsys):
    sync.list_items(*two_items, bulk=shelf)
    first, second = capsys.readouterr().out.splitlines()
    assert first.startswith(" 1. Arnott's Tim Tam 200g") and "$4.50" in first and "329607" in first
    assert second.startswith(" 2. Arnott's Milk 200g") and "$4.00" in second


def test_list_uses_last_check_when_coles_is_unreachable(two_items, capsys):
    sync.run(*two_items, notify=[].append, bulk=shelf)
    sync.list_items(*two_items, bulk=offline)
    out = capsys.readouterr().out
    assert "last check" in out and "Tim Tam" in out and "Milk" in out


def test_list_says_when_the_watchlist_is_empty(tmp_path, capsys):
    sync.list_items(tmp_path / "watchlist.json", tmp_path / "s.json", bulk=offline)
    assert "empty" in capsys.readouterr().out


@pytest.mark.parametrize("what, left", [
    ("1", ["https://www.coles.com.au/product/milk-3l-8150288"]),
    ("8150288", [329607]),
    ("https://www.coles.com.au/product/tim-tam-200g-329607",
     ["https://www.coles.com.au/product/milk-3l-8150288"]),
])
def test_remove_by_number_id_or_link(two_items, what, left):
    sync.remove(what, *two_items, bulk=offline)
    assert tracked(two_items[0]) == left


@pytest.mark.parametrize("what", ["3", "0", "999999", "milk"])
def test_remove_of_something_untracked_changes_nothing(two_items, what):
    before = two_items[0].read_text()
    sync.remove(what, *two_items, bulk=offline)
    assert two_items[0].read_text() == before


def test_remove_without_argument_lists_and_asks(two_items, capsys):
    sync.remove(None, *two_items, bulk=shelf, ask=lambda prompt: "2")
    assert "Milk" in capsys.readouterr().out
    assert tracked(two_items[0]) == [329607]


def test_remove_cancelled_with_enter(two_items):
    sync.remove(None, *two_items, bulk=shelf, ask=lambda prompt: "")
    assert len(tracked(two_items[0])) == 2


def stores_near(location, limit=20):
    return {"stores": [{"id": "1001", "name": "Coles North", "address": {"suburb": "North"}},
                       {"id": "1002", "name": "Coles South", "address": {"suburb": "South"}}]}


def test_store_saves_the_chosen_store_and_keeps_products(two_items):
    sync.choose_store("south", two_items[0], search=stores_near, ask=lambda prompt: "2")
    assert json.loads(two_items[0].read_text())["store"] == "1002"
    assert len(tracked(two_items[0])) == 2


def test_store_without_argument_shows_the_current_one(two_items, capsys):
    sync.choose_store(None, two_items[0])
    assert "1001" in capsys.readouterr().out


@pytest.mark.parametrize("argv, expected", [
    ([], ("check",)),
    (["check"], ("check",)),
    (["list"], ("list_items",)),
    (["add", "tim", "tam"], ("add", "tim tam")),
    (["remove"], ("remove", None)),
    (["remove", "2"], ("remove", "2")),
    (["store", "north", "sydney"], ("choose_store", "north sydney")),
])
def test_commands_are_dispatched(monkeypatch, argv, expected):
    called = []
    for name in ("check", "list_items", "add", "remove", "choose_store"):
        monkeypatch.setattr(sync, name, lambda *args, name=name: called.append((name, *args)))
    sync.main(argv)
    assert called == [expected]


@pytest.mark.parametrize("argv", [["nonsense"], ["add"]])
def test_bad_command_shows_usage(argv):
    with pytest.raises(SystemExit, match="usage: coles-scraper"):
        sync.main(argv)


def test_launcher_works_through_a_symlink_from_another_folder(tmp_path):
    link = tmp_path / "coles-scraper"
    link.symlink_to(Path(sync.__file__).with_name("coles-scraper"))
    for args in ([], ["help"]):
        result = subprocess.run([link, *args], cwd=tmp_path, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0 and "usage: coles-scraper" in result.stdout
