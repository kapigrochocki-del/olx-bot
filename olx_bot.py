#!/usr/bin/env python3
"""Bot OLX: iPhone 13-17 tanio -> powiadomienie na telefon (ntfy)."""
import json, math, os, re, sys, time
import requests

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
SEEN_FILE = "seen.json"
REQUIRE_DELIVERY = True      # tylko ogłoszenia z "Przesyłką OLX"
UNKNOWN_BATTERY_TIER = 0     # brak % baterii w ogłoszeniu: 0 = cena jak dla <80% (ostro), 1 = 80-90%
EXTRA_PER_STEP = 0.10        # +10% limitu za każdy stopień większej pamięci (max 2 stopnie)
MIN_RATIO = 0.40             # poniżej 40% limitu = podejrzane (części/oszustwo), pomijamy
PAGES = [0, 50]              # 100 najnowszych ogłoszeń na zapytanie
QUERIES = ["iphone 13", "iphone 14", "iphone 15", "iphone 16", "iphone 17", "iphone air"]

# model: (bateria <80%, 80-90%, >90%, bazowa pamięć GB)
TABLE = {
    "iPhone 13 mini": (750, 900, 1050, 128), "iPhone 13": (800, 950, 1100, 128),
    "iPhone 13 Pro": (1150, 1350, 1550, 128), "iPhone 13 Pro Max": (1250, 1450, 1650, 128),
    "iPhone 14": (900, 1100, 1250, 128), "iPhone 14 Plus": (1050, 1250, 1450, 128),
    "iPhone 14 Pro": (1250, 1500, 1750, 128), "iPhone 14 Pro Max": (1400, 1650, 1900, 128),
    "iPhone 15": (1200, 1450, 1650, 128), "iPhone 15 Plus": (1350, 1600, 1800, 128),
    "iPhone 15 Pro": (1700, 1950, 2250, 128), "iPhone 15 Pro Max": (1900, 2200, 2500, 256),
    "iPhone 16": (1500, 1800, 2100, 128), "iPhone 16 Plus": (1650, 1950, 2250, 128),
    "iPhone 16 Pro": (2050, 2400, 2750, 128), "iPhone 16 Pro Max": (2300, 2700, 3100, 256),
    "iPhone 17": (2800, 3200, 3600, 256), "iPhone Air": (2600, 3000, 3400, 256),
    "iPhone 17 Pro": (3300, 3700, 4100, 256), "iPhone 17 Pro Max": (3700, 4200, 4700, 256),
}

BAD = ["uszkodz", "pęknię", "pekni", "pęknięt", "rozbit", "zbit", "na części", "na czesci",
       "do naprawy", "do remontu", "nie działa", "nie dziala", "nie włącza", "nie wlacza",
       "zablokowan", "simlock", "sim lock", "icloud lock", "mdm", "wada", "defekt", "usterk",
       "problem z", "wymaga", "podróbka", "replika", "atrapa", "makieta", "kopia", "clone",
       "etui", "szkło", "szklo", "tylko pudełko", "samo pudełko", "uszkodzon", "zalany", "po zalaniu"]


def detect_model(title):
    t = title.lower()
    if re.search(r"iphone\s*-?(17\s*)?air\b", t):
        return "iPhone Air"
    m = re.search(r"iphone\s*-?(1[3-7])\s*(pro\s*max|promax|pro|plus|mini)?\b", t)
    if not m:
        return None
    suffix = (m.group(2) or "").replace(" ", "")
    name = {"": "", "promax": " Pro Max", "pro": " Pro", "plus": " Plus", "mini": " mini"}[suffix]
    model = f"iPhone {m.group(1)}{name}"
    return model if model in TABLE else None


def detect_storage(title, desc):
    for text in (title, desc):
        m = re.search(r"\b(\d{2,3})\s*gb\b|\b(1)\s*tb\b", text.lower())
        if m:
            return 1024 if m.group(2) else int(m.group(1))
    return None


def detect_battery(text):
    t = text.lower()
    m = (re.search(r"(?:bateri\w*|kondycj\w*|zdrowi\w*|battery|akumulator\w*)[^0-9%]{0,25}(\d{2,3})\s*%", t)
         or re.search(r"(\d{2,3})\s*%\s*(?:bateri|kondycj|zdrowi|battery)", t))
    if m and 50 <= int(m.group(1)) <= 100:
        return int(m.group(1))
    return None


def looks_damaged(text):
    t = text.lower()
    t = re.sub(r"\b(bez|brak|nie ma|nie posiada|zero)\b[^.,;\n]{0,25}", " ", t)  # "bez rys", "bez uszkodzeń"
    return any(w in t for w in BAD)


def has_olx_delivery(offer):
    rock = (offer.get("delivery") or {}).get("rock") or {}
    return bool(rock.get("active"))


def get_price(offer):
    for p in offer.get("params", []):
        if p.get("key") == "price":
            v = p.get("value", {})
            if v.get("currency", "PLN") == "PLN" and v.get("value") is not None:
                return float(v["value"])
    return None


def get_state(offer):
    for p in offer.get("params", []):
        if p.get("key") == "state":
            return (p.get("value") or {}).get("key")
    return None


def evaluate(offer):
    """Zwraca dict z danymi do powiadomienia albo None."""
    title, desc = offer.get("title", ""), re.sub(r"<[^>]+>", " ", offer.get("description", ""))
    model = detect_model(title)
    price = get_price(offer)
    if not model or price is None:
        return None
    if get_state(offer) == "damaged" or looks_damaged(title + " . " + desc):
        return None
    if REQUIRE_DELIVERY and not has_olx_delivery(offer):
        return None
    battery = detect_battery(title + " . " + desc)
    tier = UNKNOWN_BATTERY_TIER if battery is None else (0 if battery < 80 else 1 if battery <= 90 else 2)
    base = TABLE[model][3]
    storage = detect_storage(title, desc) or base
    if storage < base:
        return None
    steps = min(2, round(math.log2(storage / base)))
    limit = TABLE[model][tier] * (1 + EXTRA_PER_STEP * steps)
    if price > limit or price < MIN_RATIO * TABLE[model][tier]:
        return None
    return dict(model=model, price=price, limit=limit, battery=battery, storage=storage, url=offer.get("url"))


def fetch(query, offset):
    r = requests.get("https://www.olx.pl/api/v1/offers/",
                     params={"offset": offset, "limit": 50, "query": query, "sort_by": "created_at:desc"},
                     headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
                              "Accept": "application/json"}, timeout=30)
    r.raise_for_status()
    return r.json().get("data", [])


def notify(d):
    bat = f"{d['battery']}%" if d["battery"] is not None else "brak info (liczone jak <80%)"
    r = requests.post("https://ntfy.sh/", json={
        "topic": NTFY_TOPIC, "priority": 4, "tags": ["iphone"], "click": d["url"],
        "title": f"{d['model']} – {d['price']:.0f} zł",
        "message": f"Limit wg tabeli: {d['limit']:.0f} zł\nBateria: {bat} | Pamięć: {d['storage']} GB\n{d['url']}",
    }, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"ntfy {r.status_code}: {r.text}")


def run_once(debug=False):
    seen = set(json.load(open(SEEN_FILE))) if os.path.exists(SEEN_FILE) else set()
    first_run = not os.path.exists(SEEN_FILE)
    changed, checked = first_run, 0
    for q in QUERIES:
        for off in PAGES:
            try:
                offers = fetch(q, off)
            except Exception as e:
                print(f"Błąd pobierania '{q}' ({off}): {e}")
                continue
            for o in offers:
                checked += 1
                if debug and checked == 1:
                    print("DEBUG delivery:", json.dumps(o.get("delivery")), "| params:", [p.get("key") for p in o.get("params", [])])
                oid = str(o.get("id"))
                if oid in seen:
                    continue
                d = evaluate(o)
                if not d:
                    continue
                try:
                    notify(d)
                except Exception as e:
                    print("Błąd powiadomienia:", e)
                    continue
                seen.add(oid)
                changed = True
                print("WYSŁANO:", d["model"], d["price"], d["url"])
    print(f"Sprawdzono ogłoszeń: {checked}")
    if changed:
        json.dump(sorted(seen), open(SEEN_FILE, "w"))


if __name__ == "__main__":
    if not NTFY_TOPIC:
        sys.exit("Brak NTFY_TOPIC (ustaw sekret / zmienną środowiskową).")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", NTFY_TOPIC):
        sys.exit("NTFY_TOPIC może zawierać tylko litery a-z, cyfry, - i _ (bez spacji, max 64 znaki).")
    if "--test" in sys.argv:
        notify(dict(model="iPhone 15 Pro (TEST)", price=1700, limit=1950, battery=88, storage=128,
                    url="https://www.olx.pl"))
        print("Wysłano testowe powiadomienie.")
        sys.exit(0)
    if "--loop" in sys.argv:           # tryb ciągły na własnym komputerze/serwerze
        while True:
            run_once("--debug" in sys.argv)
            time.sleep(120)
    run_once("--debug" in sys.argv)
