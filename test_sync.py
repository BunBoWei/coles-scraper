import csv
import json
from datetime import date, timedelta

import pytest

import sync
from coles.fetch import ColesBlocked


def card(pid, price=6.0, was=None):
    return {"id": pid, "name": "Tim Tam", "brand": "Arnott's", "size": "200g", "link": "l",
            "is_available": True,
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


def check(paths, *cards, missing=()):
    """One sync run; returns the Discord messages it sent."""
    sent = []
    sync.run(*paths, notify=sent.append, bulk=fake_bulk(*cards, missing=missing))
    return sent


def test_no_alert_on_first_run_or_unchanged_price(paths):
    assert check(paths, card(329607)) == []
    assert check(paths, card(329607)) == []


def test_alerts_on_price_drop_and_rise(paths):
    check(paths, card(329607, 6.0))
    [drop] = check(paths, card(329607, 4.5))
    assert "Tim Tam" in drop and "$6.00 -> $4.50" in drop and "\U0001F53B" in drop
    [rise] = check(paths, card(329607, 6.0))
    assert "$4.50 -> $6.00" in rise and "\U0001F53A" in rise


@pytest.mark.parametrize("gap", [
    dict(cards=[{**card(329607), "pricing": None}]),
    dict(cards=[card(111111)], missing=[329607]),
])
def test_price_is_remembered_while_product_is_unavailable(paths, gap):
    paths[0].write_text(json.dumps({"products": [329607, 111111]}))
    check(paths, card(329607, 6.0), card(111111))
    assert check(paths, *gap["cards"], missing=gap.get("missing", ())) == []
    [message] = check(paths, card(329607, 4.0), card(111111))
    assert "$6.00 -> $4.00" in message


def test_failed_alert_is_retried_next_run(paths):
    check(paths, card(329607, 6.0))

    def down(message):
        raise OSError("discord down")

    with pytest.raises(OSError):
        sync.run(*paths, notify=down, bulk=fake_bulk(card(329607, 4.0)))
    assert len(check(paths, card(329607, 4.0))) == 1


def test_long_alerts_are_split_under_discord_limit():
    chunks = sync.split_message(["x" * 900] * 5)
    assert len(chunks) == 3 and all(len(c) <= 2000 for c in chunks)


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
    return "\n".join(sent)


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
    assert f"{label}" in message
    assert f"${price:.2f}, {percent}% below usual $6.00" in message
    assert f"$6.00 -> ${price:.2f}" in message
    assert message.count("Tim Tam") == 1


def test_small_drop_is_a_price_change_not_a_deal(paths):
    day(paths, 0, 6.0)
    message = day(paths, 1, 5.5)
    assert "$6.00 -> $5.50" in message and "deal" not in message


def test_usual_price_ignores_days_on_special(paths):
    day(paths, 0, 6.0)
    for number in range(1, 10):
        day(paths, number, 3.0, was=6.0)
    day(paths, 10, 6.0)
    assert "50% below usual $6.00" in day(paths, 11, 3.0, was=6.0)


def test_special_at_the_usual_price_is_not_a_deal(paths):
    day(paths, 0, 6.0)
    assert day(paths, 1, 6.0, was=9.0) == ""


def test_first_sight_of_a_special_is_judged_by_the_was_price(paths):
    message = day(paths, 0, 4.0, was=8.0)
    assert "Great deal" in message and "50% below the shop's was price $8.00" in message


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
    assert "25% below usual $6.00" in day(paths, 201, 4.5, was=6.0)


def test_history_of_another_store_is_ignored(paths):
    day(paths, 0, 12.0, store="716")
    day(paths, 1, 6.0)
    assert "25% below usual $6.00" in day(paths, 2, 4.5, was=6.0)
