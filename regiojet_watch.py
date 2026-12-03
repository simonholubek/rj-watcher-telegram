#!/usr/bin/env python3
"""
RegioJet watcher: sleduje volne miesta na viacerych spojoch podla config.json
a posiela upozornenia do Discordu.

Rezimy sledovania (pole "mode"):
  all      kazde volne miesto v triede
  seats    len sedadla vypisane v "seats"
  singles  len samostatne sedadla v Relaxe (bez suseda na svojej strane uličky, mimo sedadiel
           pri stole). Vozne aj sedadla si skript zisti sam z obrazku rozlozenia vozna
           (layoutURL v odpovedi RegioJetu). Format SVG vychadza z projektu regiojet-mcp
           (MIT, Petr Vaclavek).

Upozornenie na NOVY VOZEN chodi pri kazdom spoji vzdy, bez ohladu na sledovanu triedu,
a uvadza typ vozna (Low cost / Standard / Relax / Relax s Businessom).

Pouzitie:
  python3 regiojet_watch.py --check-config      # skontroluje config.json a classes.json
  python3 regiojet_watch.py --test              # posle testovaciu spravu do Discordu
  python3 regiojet_watch.py --discover          # vypise vozne, sedadla a rozlozenia (uklada SVG)
  python3 regiojet_watch.py --once              # jedna kontrola vsetkych spojov
  python3 regiojet_watch.py                     # lokalne: opakuje kontrolu stale (INTERVAL_SECONDS)
  python3 regiojet_watch.py --loop 20400 300    # kontrola kazdych 300 s, spolu 20400 s (GitHub Actions)

Premenne prostredia:
  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID  (upozornenia na Telegram; NIKDY ich nevkladajte do suborov)
  DISCORD_WEBHOOK_URL  (upozornenia na Discord; volitelne, moze byt aj spolu s Telegramom)
  DISCORD_MENTION      (volitelne; predvolene @everyone)
  NTFY_TOPIC           (volitelne; zaloha cez ntfy.sh)
  INTERVAL_SECONDS     (lokalny rezim; predvolene 300)
  CONFIG_FROM_GIT=1    (config sa pred kazdou kontrolou nacita z gitu - zmeny prejdu do ~5 minut)
  ANNOUNCE_START=0     (pri starte behu sa spoje neoznamuju; predvolene 1 = oznamia sa)
"""
import html
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.environ.get("CONFIG_FILE", os.path.join(HERE, "config.json"))
CLASSES_FILE = os.environ.get("CLASSES_FILE", os.path.join(HERE, "classes.json"))
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
DISCORD_MENTION = os.environ.get("DISCORD_MENTION") or "@everyone"
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
INTERVAL_SECONDS = int(os.environ.get("INTERVAL_SECONDS", "300"))

URL = "https://brn-ybus-pubapi.sa.cz/restapi/routes/freeSeats"
HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "sk-SK,sk;q=0.9,en;q=0.7",
    "content-type": "application/1.1.0+json",
    "origin": "https://regiojet.sk",
    "referer": "https://regiojet.sk/",
    "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36",
    "x-application-origin": "WEB",
    "x-currency": "EUR",
    "x-lang": "sk",
}

CLASS_SHORT = {}   # kluc triedy -> kratky nazov (plni sa z classes.json)


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------- upozornenia
def notify(title, msg, url=None, ping=True, timeout=15):
    """Posle upozornenie na Telegram a/alebo Discord (podla nastavenych premennych).
    ping=True: Discord prida zmienku (DISCORD_MENTION), Telegram posle bezny zvuk. ping=False:
    informativna sprava (Discord bez zmienky, Telegram potichu)."""
    text = (f"{DISCORD_MENTION} " if ping else "") + f"**{title}**\n{msg}"
    if url:
        text += f"\n{url}"
    print(f"[upozornenie] {title}: {msg}")
    sent = False
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        sent = True
        bell = "\U0001F514 " if ping else ""
        tg = (f"{bell}<b>{html.escape(title)}</b>\n{html.escape(msg)}"
              + (f"\n{html.escape(url)}" if url else ""))
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": tg[:4000], "parse_mode": "HTML",
                      "disable_web_page_preview": True, "disable_notification": not ping},
                timeout=timeout,
            )
            if not r.ok:
                print("Telegram chyba:", r.status_code, r.text[:200])
        except Exception as e:
            print("Telegram notifikacia zlyhala:", type(e).__name__)   # bez URL (obsahuje token)
    if DISCORD_WEBHOOK_URL:
        sent = True
        try:
            r = requests.post(
                DISCORD_WEBHOOK_URL,
                json={"content": text[:1900]},
                headers={"User-Agent": "regiojet-watcher/3.0"},
                timeout=timeout,
            )
            if not r.ok:
                print("Discord chyba:", r.status_code, r.text[:200])
        except Exception as e:
            print("Discord notifikacia zlyhala:", type(e).__name__)
    if NTFY_TOPIC:
        sent = True
        try:
            requests.post(
                f"https://ntfy.sh/{NTFY_TOPIC}",
                data=(msg + (f"\n{url}" if url else "")).encode("utf-8"),
                headers={"Title": title.encode("utf-8"), "Priority": "high", "Tags": "train"},
                timeout=timeout,
            )
        except Exception as e:
            print("ntfy notifikacia zlyhala:", type(e).__name__)
    if not sent:
        print("[Ziadny kanal na upozornenia nie je nastaveny - nastavte TELEGRAM_BOT_TOKEN a "
              "TELEGRAM_CHAT_ID, alebo DISCORD_WEBHOOK_URL]")


# --------------------------------------------------------------- konfiguracia
def _load_json(path):
    name = os.path.basename(path)
    text = None
    if os.environ.get("CONFIG_FROM_GIT") == "1":
        branch = os.environ.get("GIT_BRANCH", "main")
        try:
            subprocess.run(["git", "fetch", "-q", "origin", branch],
                           check=True, capture_output=True, timeout=60)
            r = subprocess.run(["git", "show", f"origin/{branch}:{name}"],
                               check=True, capture_output=True, text=True, timeout=30)
            text = r.stdout
        except Exception as e:
            print(f"[git] {name} sa nepodarilo nacitat z gitu ({e}); pouzivam lokalny subor")
    if text is None:
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            raise ConfigError(f"Subor {name} neexistuje.")
    try:
        return json.loads(text)
    except ValueError as e:
        raise ConfigError(f"{name} nie je platny JSON: {e}")


def _norm_class(s):
    return re.sub(r"[\s_\-]+", "", str(s).strip().lower())


def parse_link(url):
    q = parse_qs(urlparse(str(url)).query)
    out = []
    for key in ("routeId", "fromStationId", "toStationId"):
        v = q.get(key, [""])[0]
        if not v.isdigit():
            raise ValueError(f'v odkaze chyba parameter "{key}" (skopirujte cely odkaz zo stranky vyberu sedadiel)')
        out.append(int(v))
    return tuple(out)


def booking_link(url, class_key):
    """Z vseobecneho odkazu (napr. .../reservation/fare/there?routeId=...) spravi odkaz na vyber
    sedadiel pre zvolenu triedu (.../reservation/seating/there?...&seatClassKey=...)."""
    u = urlparse(str(url))
    q = {k: v[0] for k, v in parse_qs(u.query).items() if k != "seatClassKey"}
    q["seatClassKey"] = class_key
    path = u.path.replace("/fare/", "/seating/")
    return urlunparse((u.scheme or "https", u.netloc, path, "", urlencode(q), ""))


def _seat_map(raw, what):
    out = {}
    for car, lst in (raw or {}).items():
        out[int(car)] = {int(x) for x in lst}
    return out


def build_watches():
    """Vrati (zoznam_spojov, zoznam_chyb). Chybny spoj sa preskoci, ostatne bezia dalej."""
    cfg = _load_json(CONFIG_FILE)
    classes_raw = _load_json(CLASSES_FILE)
    classes = {_norm_class(k): v for k, v in classes_raw.items() if isinstance(v, dict)}
    CLASS_SHORT.clear()
    for k, v in classes.items():
        if v.get("key"):
            CLASS_SHORT[v["key"]] = v.get("short") or str(v.get("label", k)).split(" (")[0]
    items = cfg.get("watches") if isinstance(cfg, dict) else None
    if not isinstance(items, list):
        raise ConfigError('config.json musi obsahovat zoznam "watches".')

    watches, errors, names = [], [], set()
    for i, item in enumerate(items, 1):
        label = f"spoj #{i}"
        try:
            if not isinstance(item, dict):
                raise ValueError("polozka nie je objekt {...}")
            name = str(item.get("name", "")).strip()
            if not name:
                raise ValueError('chyba "name"')
            label = f'"{name}"'
            if item.get("enabled", True) is False:
                continue
            if name in names:
                raise ValueError('"name" sa opakuje, kazdy spoj musi mat iny nazov')
            names.add(name)

            route, frm, to = parse_link(item.get("url", ""))

            cls = _norm_class(item.get("class", ""))
            if cls not in classes:
                raise ValueError(f'neznama trieda "{item.get("class")}" (v classes.json su: {", ".join(classes)})')
            key = item.get("class_key") or classes[cls].get("key")
            if not key:
                raise ValueError(f'trieda "{cls}" nema v classes.json vyplneny "key" '
                                 f'(zistite ho z odkazu: seatClassKey=...)')
            class_label = classes[cls].get("label", cls)

            mode = str(item.get("mode", "all")).strip().lower()
            if mode not in ("all", "seats", "singles"):
                raise ValueError('"mode" musi byt "all", "seats" alebo "singles"')
            if mode == "singles" and cls != "relax":
                raise ValueError('"mode": "singles" je len pre triedu "relax" (samostatne sedadla su len v Relaxe)')

            seats = {}
            if mode == "seats":
                seats = _seat_map(item.get("seats"), "seats")
                if not seats:
                    raise ValueError('rezim "seats" vyzaduje "seats": {"4": [45, 55], "5": [94, 88]}')

            cars = item.get("cars")
            cars = {int(c) for c in cars} if cars else None
            exclude = _seat_map(item.get("exclude"), "exclude")   # volitelne: rucne vynechat
            include = _seat_map(item.get("include"), "include")   # volitelne: vynutit sedadlo pri stole

            tariffs = item.get("tariffs") or ["REGULAR"]
            sig = json.dumps({
                "r": route, "f": frm, "t": to, "k": key, "m": mode,
                "s": {str(c): sorted(v) for c, v in sorted(seats.items())},
                "c": sorted(cars) if cars else None,
                "x": {str(c): sorted(v) for c, v in sorted(exclude.items())},
                "i": {str(c): sorted(v) for c, v in sorted(include.items())},
            }, sort_keys=True)

            watches.append({
                "name": name, "url": str(item["url"]), "link": booking_link(item["url"], key),
                "route": route, "frm": frm, "to": to,
                "class_name": cls, "class_key": key, "class_label": class_label,
                "mode": mode, "seats": seats, "cars": cars, "exclude": exclude, "include": include,
                "tariffs": tariffs,
                "alert_new_car": item.get("alert_new_car", True) is not False,
                "signature": sig,
            })
        except (ValueError, TypeError, KeyError) as e:
            errors.append(f"{label}: {e}")
    return watches, errors


# ------------------------------------------------------------------------ API
def fetch(w, class_key=None):
    """Odpoved API, alebo None, ak je trieda vypredana (RegioJet vtedy vracia HTTP 400
    "Sedadla jiz nejsou k dispozici")."""
    body = {
        "sections": [{"sectionId": w["route"], "fromStationId": w["frm"], "toStationId": w["to"]}],
        "seatPreference": {"seatClass": class_key or w["class_key"], "tariffs": w["tariffs"]},
    }
    r = requests.post(URL, data=json.dumps(body), headers=HEADERS, timeout=20)
    if not r.ok:
        if r.status_code == 400 and "nejsou k dispozici" in r.text:
            return None
        print(f"[{w['name']}] HTTP {r.status_code}: {r.text[:300]}")
        r.raise_for_status()
    return r.json()


def parse(data, class_key):
    """Vrati ({cislo_vozna: {"free": set, "has_class": bool, "layouts": [url], "classes": [kluce]}},
    set(tried)). "free" = volne sedadla danej triedy; "layouts" = odkazy na SVG rozlozenia."""
    if isinstance(data, dict):
        data = [data]
    cars, seen = {}, set()
    for section in data:
        for v in section.get("vehicles", []):
            car = v.get("number")
            try:
                car = int(car)
            except (TypeError, ValueError):
                pass
            names = [sc.get("name") for sc in v.get("seatClasses") or []
                     if isinstance(sc, dict) and sc.get("name")]
            seen.update(names)
            d = cars.setdefault(car, {"free": set(), "all": set(), "has_class": True, "layouts": [], "classes": []})
            for n in names:
                if n not in d["classes"]:
                    d["classes"].append(n)
            if names and class_key not in names:
                d["has_class"] = False
            for deck in v.get("decks") or []:
                free_list = deck.get("freeSeats") or []
                every = free_list + (deck.get("occupiedSeats") or [])
                if every and not any(x.get("seatClass") in (None, class_key) for x in every):
                    continue  # poschodie obsahuje len ine triedy
                for x in every:
                    if x.get("seatClass") not in (None, class_key):
                        continue
                    if x.get("index") is not None:
                        d["all"].add(int(x["index"]))
                for x in free_list:
                    if x.get("seatClass") not in (None, class_key):
                        continue
                    if x.get("selectable") is False:
                        continue
                    if x.get("index") is not None:
                        d["free"].add(int(x["index"]))
                url = deck.get("layoutURL") or deck.get("layoutUrl")
                if url and url not in d["layouts"]:
                    d["layouts"].append(url)
    return cars, seen


def car_type(classes):
    """Typ vozna z kluchov tried: Low cost / Standard / Relax / Relax s Businessom (+ nezname kluce)."""
    if not classes:
        return "neznámy typ"
    names = {CLASS_SHORT[k] for k in classes if k in CLASS_SHORT}
    unknown = [k for k in classes if k not in CLASS_SHORT]
    order = ["Low cost", "Standard", "Relax", "Business"]
    if "Relax" in names and "Business" in names:
        parts = [n for n in order if n in names and n not in ("Relax", "Business")]
        parts += ["Relax s Businessom"] + sorted(n for n in names if n not in order)
    else:
        parts = [n for n in order if n in names] + sorted(n for n in names if n not in order)
    parts += unknown
    label = " + ".join(parts)
    if label == "Relax":
        label = "Čisto Relax"
    if unknown:
        label += f" [kľúče: {', '.join(classes)}]"
    return label


# --------------------------------------------------- rozlozenie vozna (SVG)
LAYOUT_TTL = 3600        # rozlozenie sa stahuje najviac raz za hodinu
_layout_cache = {}       # url -> (cas, vysledok analyzy)
_FLOAT = r"[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?"
_IDENT = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _floats(s):
    return [float(x) for x in re.findall(_FLOAT, s or "")]


def _mul(m1, m2):
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (a1 * a2 + c1 * b2, b1 * a2 + d1 * b2, a1 * c2 + c1 * d2, b1 * c2 + d1 * d2,
            a1 * e2 + c1 * f2 + e1, b1 * e2 + d1 * f2 + f1)


def _parse_transform(t):
    m = _IDENT
    for name, args in re.findall(r"(matrix|translate|scale|rotate)\s*\(([^)]*)\)", t or ""):
        n = _floats(args)
        if name == "matrix" and len(n) == 6:
            part = tuple(n)
        elif name == "translate" and n:
            part = (1, 0, 0, 1, n[0], n[1] if len(n) > 1 else 0.0)
        elif name == "scale" and n:
            part = (n[0], 0, 0, n[1] if len(n) > 1 else n[0], 0, 0)
        elif name == "rotate" and n:
            r = math.radians(n[0])
            rot = (math.cos(r), math.sin(r), -math.sin(r), math.cos(r), 0, 0)
            if len(n) == 3:
                part = _mul(_mul((1, 0, 0, 1, n[1], n[2]), rot), (1, 0, 0, 1, -n[1], -n[2]))
            else:
                part = rot
        else:
            continue
        m = _mul(m, part)
    return m


def _apply(m, x, y):
    return m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5]


def _css_fills(root):
    css = {}
    for el in root.iter():
        if _local(el.tag) == "style" and el.text:
            for sel, body in re.findall(r"([^{}]+)\{([^}]*)\}", el.text):
                fm = re.search(r"(?:^|;)\s*fill\s*:\s*([^;]+)", body)
                if fm:
                    for part in sel.split(","):
                        part = part.strip()
                        if part.startswith("."):
                            css[part[1:]] = fm.group(1).strip()
    return css


def _fill_of(el, css):
    fill = el.get("fill")
    style = el.get("style") or ""
    sm = re.search(r"(?:^|;)\s*fill\s*:\s*([^;]+)", style)
    if sm:
        fill = sm.group(1).strip()
    if not fill:
        for cls in (el.get("class") or "").split():
            if cls in css:
                fill = css[cls]
    return fill


def _rgb(fill):
    if not fill:
        return None
    f = fill.strip().lower()
    m = re.fullmatch(r"#([0-9a-f]{3})", f)
    if m:
        return tuple(int(c * 2, 16) for c in m.group(1))
    m = re.fullmatch(r"#([0-9a-f]{6})", f)
    if m:
        return tuple(int(m.group(1)[i:i + 2], 16) for i in (0, 2, 4))
    m = re.fullmatch(r"rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", f)
    if m:
        return tuple(int(x) for x in m.groups())
    return None


def _is_table_color(fill):
    """Hnedo-bezova farba ako maju stoly na plane (priblizne #A67C52)."""
    c = _rgb(fill)
    if not c:
        return False
    r, g, b = c
    hi, lo = max(c), min(c)
    sat = (hi - lo) / hi if hi else 0
    return r > g > b and r - b >= 45 and 100 <= r <= 215 and b <= 130 and 0.25 <= sat <= 0.7


def _path_bbox(d):
    toks = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|" + _FLOAT, d or "")
    argc = {"M": 2, "L": 2, "T": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "A": 7, "Z": 0}
    xs, ys = [], []
    cx = cy = sx = sy = 0.0
    cmd, i = None, 0

    def add(x, y):
        xs.append(x)
        ys.append(y)

    while i < len(toks):
        t = toks[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in "Zz":
                cx, cy = sx, sy
            continue
        if cmd is None:
            break
        up, rel = cmd.upper(), cmd.islower()
        n = argc[up]
        args = [float(v) for v in toks[i:i + n]]
        if len(args) < n or n == 0:
            break
        i += n
        ox, oy = (cx, cy) if rel else (0.0, 0.0)
        if up in ("M", "L", "T"):
            cx, cy = args[0] + ox, args[1] + oy
            add(cx, cy)
            if up == "M":
                sx, sy = cx, cy
                cmd = "l" if rel else "L"
        elif up == "H":
            cx = args[0] + (cx if rel else 0.0)
            add(cx, cy)
        elif up == "V":
            cy = args[0] + (cy if rel else 0.0)
            add(cx, cy)
        elif up in ("C", "S", "Q"):
            pts = [(args[k] + ox, args[k + 1] + oy) for k in range(0, n, 2)]
            for p in pts:
                add(*p)
            cx, cy = pts[-1]
        elif up == "A":
            cx, cy = args[5] + ox, args[6] + oy
            add(cx, cy)
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def _shape_bbox(el, name):
    if name == "rect":
        x, y = _floats(el.get("x") or "0")[:1] or [0.0], _floats(el.get("y") or "0")[:1] or [0.0]
        w, h = _floats(el.get("width") or "0")[:1] or [0.0], _floats(el.get("height") or "0")[:1] or [0.0]
        return x[0], y[0], x[0] + w[0], y[0] + h[0]
    if name in ("polygon", "polyline"):
        n = _floats(el.get("points"))
        if len(n) < 4:
            return None
        xs, ys = n[0::2], n[1::2]
        return min(xs), min(ys), max(xs), max(ys)
    if name == "path":
        return _path_bbox(el.get("d"))
    return None


_TABLE_HINT = re.compile(r"tabl|stol|stůl", re.I)


def _layout_xml(svg):
    """Vrati (sedadla [(cislo,x,y)], ulicka_x, stoly [(x1,y1,x2,y2)]) z SVG (cez XML).
    Rozklada aj <use> (opakovane pouzite <symbol>, v ktorych byvaju stoly)."""
    root = ET.fromstring(svg)
    css = _css_fills(root)
    ids = {el.get("id"): el for el in root.iter() if el.get("id")}
    seats, tables = [], []

    def add_table(el, name, m):
        bb = _shape_bbox(el, name)
        if not bb:
            return
        pts = [_apply(m, bb[0], bb[1]), _apply(m, bb[2], bb[1]),
               _apply(m, bb[0], bb[3]), _apply(m, bb[2], bb[3])]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        if max(xs) - min(xs) > 4 and max(ys) - min(ys) > 4:
            tables.append((min(xs), min(ys), max(xs), max(ys)))

    def walk(el, parent_m, in_table, depth=0):
        name = _local(el.tag)
        if depth > 12 or name in ("symbol", "defs", "clipPath", "mask"):
            return
        m = _mul(parent_m, _parse_transform(el.get("transform")))
        hint = in_table or bool(_TABLE_HINT.search((el.get("id") or "") + " " + (el.get("class") or "")))
        if name == "use":
            ref = (el.get("{http://www.w3.org/1999/xlink}href") or el.get("href") or "").lstrip("#")
            tgt = ids.get(ref)
            if tgt is not None:
                xv = _floats(el.get("x"))[:1] or [0.0]
                yv = _floats(el.get("y"))[:1] or [0.0]
                um = _mul(m, (1, 0, 0, 1, xv[0], yv[0]))
                if _local(tgt.tag) == "symbol":
                    vbn = _floats(tgt.get("viewBox"))
                    wv, hv = _floats(el.get("width"))[:1], _floats(el.get("height"))[:1]
                    if len(vbn) == 4 and vbn[2] and vbn[3]:
                        sx = wv[0] / vbn[2] if wv else 1.0
                        sy = hv[0] / vbn[3] if hv else 1.0
                        um = _mul(_mul(um, (sx, 0, 0, sy, 0, 0)), (1, 0, 0, 1, -vbn[0], -vbn[1]))
                    for ch in tgt:
                        walk(ch, um, hint, depth + 1)
                else:
                    walk(tgt, um, hint, depth + 1)
            return
        if name == "text":
            idm = re.fullmatch(r"n(\d+)", el.get("id") or "")
            if idm:
                xv = _floats(el.get("x"))[:1] or [0.0]
                yv = _floats(el.get("y"))[:1] or [0.0]
                px, py = _apply(m, xv[0], yv[0])
                seats.append((int(idm.group(1)), px, py))
        elif name in ("rect", "polygon", "polyline", "path"):
            if hint or _is_table_color(_fill_of(el, css)):
                add_table(el, name, m)
        for ch in el:
            walk(ch, m, hint, depth + 1)

    walk(root, _IDENT, False)
    if not seats:
        raise ValueError("v rozlozeni sa nenasli cisla sedadiel")
    vb = root.get("viewBox")
    vbn = _floats(vb) if vb else []
    if len(vbn) == 4:
        aisle = vbn[0] + vbn[2] / 2
    else:
        xs = [p[1] for p in seats]
        aisle = (min(xs) + max(xs)) / 2
    # velke plochy (napr. pozadie vozna) nie su stoly
    if len(vbn) == 4:
        tables = [t for t in tables if (t[2] - t[0]) < 0.9 * vbn[2] or (t[3] - t[1]) < 0.2 * vbn[3]]
    return seats, aisle, tables


def _layout_regex(svg):
    """Zalozny rozbor, ak SVG nie je platne XML: len cisla sedadiel, bez stolov."""
    seats = []
    for m in re.finditer(r"<text\b([^>]*)>", svg):
        attrs = m.group(1)
        idm = re.search(r'\bid="n(\d+)"', attrs)
        tm = re.search(r'\btransform="([^"]*)"', attrs)
        if not idm or not tm:
            continue
        mm = _parse_transform(tm.group(1))
        x, y = _apply(mm, 0.0, 0.0)
        seats.append((int(idm.group(1)), x, y))
    if not seats:
        raise ValueError("v rozlozeni sa nenasli cisla sedadiel")
    vb = re.search(r'viewBox="([^"]*)"', svg)
    vbn = _floats(vb.group(1)) if vb else []
    if len(vbn) == 4:
        aisle = vbn[0] + vbn[2] / 2
    else:
        xs = [p[1] for p in seats]
        aisle = (min(xs) + max(xs)) / 2
    return seats, aisle, []


def _find_aisle(seats, default):
    """Ulicka = najvacsia medzera medzi stlpcami sedadiel (x)."""
    xs = sorted(p[1] for p in seats)
    cols = []
    for x in xs:
        if cols and x - cols[-1][-1] <= 20:
            cols[-1].append(x)
        else:
            cols.append([x])
    if len(cols) < 2:
        return default
    centers = [sum(c) / len(c) for c in cols]
    gap, i = max((b - a, k) for k, (a, b) in enumerate(zip(centers, centers[1:])))
    return (centers[i] + centers[i + 1]) / 2


def _singles(seats, aisle, tolerance=8.0):
    """Sedadla, ktore nemaju suseda na svojej strane uličky (rad = rovnake y).
    Ak su samostatne sedadla na oboch stranach, berie sa strana, kde ich je viac
    (v Relaxe je to jeden stlpec samostatnych sedadiel)."""
    per_side = []
    for left in (True, False):
        side = [p for p in seats if (p[1] < aisle) == left]
        rows = []
        for p in sorted(side, key=lambda q: q[2]):
            if rows and p[2] - rows[-1][-1][2] <= tolerance:
                rows[-1].append(p)
            else:
                rows.append([p])
        per_side.append({row[0][0] for row in rows if len(row) == 1})
    return per_side[0] if len(per_side[0]) >= len(per_side[1]) else per_side[1]


def _table_seats(seats, aisle, tables):
    """Sedadla, ktore sedia oproti sebe cez stol: na oboch stranach stola (nad a pod nim) je
    do vzdialenosti jedneho radu sedadlo; vyberie sa vzdy najblizsie z kazdej strany."""
    if not tables:
        return set()
    xr = max(p[1] for p in seats) - min(p[1] for p in seats)
    result = set()
    for left in (True, False):
        side = [p for p in seats if (p[1] < aisle) == left]
        if len(side) < 2:
            continue
        ys = sorted(p[2] for p in side)
        gaps = sorted(b - a for a, b in zip(ys, ys[1:]) if b - a > 8)
        pitch = gaps[len(gaps) // 2] if gaps else 60.0
        for x1, y1, x2, y2 in tables:
            spans = (x2 - x1) > 0.9 * xr and x1 < aisle < x2
            if not spans and (((x1 + x2) / 2 < aisle) != left):
                continue
            cy = (y1 + y2) / 2
            above, below = [], []
            for n, px, py in side:
                dx = max(x1 - px, px - x2, 0.0)
                dy = max(y1 - py, py - y2, 0.0)
                dist = math.hypot(dx, dy)
                if dist <= pitch:
                    (above if py < cy else below).append((dist, n))
            if above and below:
                result.add(min(above)[1])
                result.add(min(below)[1])
    return result


def parse_layout(svg):
    """Surovy rozbor rozlozenia: sedadla, ulicka, stoly."""
    if len(svg) > 3_000_000:
        raise ValueError("rozlozenie je neocakavane velke")
    try:
        seats, aisle, tables = _layout_xml(svg)
    except Exception:
        seats, aisle, tables = _layout_regex(svg)
    return {"seats": seats, "aisle": aisle, "tables": tables}


def analyze_layout(svg, members=None):
    """Samostatne sedadla a sedadla pri stole. `members` = cisla sedadiel sledovanej triedy
    (z odpovede API); ostatne sedadla (napr. kupe Businessu) sa ignoruju."""
    return analyze_raw(parse_layout(svg), members)


def analyze_raw(raw, members=None):
    seats = raw["seats"]
    if members:
        sel = [p for p in seats if p[0] in members]
        if len(sel) >= 3:
            seats = sel
    aisle = _find_aisle(seats, raw["aisle"])
    singles = _singles(seats, aisle)
    return {"singles": singles, "table": _table_seats(seats, aisle, raw["tables"]) & singles,
            "tables_found": len(raw["tables"]), "seats": len(seats), "aisle": aisle}


def get_layout(url):
    """Surovy rozbor rozlozenia (z cache najviac LAYOUT_TTL), alebo None, ak sa nacitat nepodarilo."""
    now = time.time()
    hit = _layout_cache.get(url)
    if hit and now - hit[0] < LAYOUT_TTL:
        return hit[1]
    try:
        r = requests.get(url, headers={"user-agent": HEADERS["user-agent"]}, timeout=20)
        r.raise_for_status()
        res = parse_layout(r.text)
        _layout_cache[url] = (now, res)
        return res
    except Exception as e:
        print(f"[rozlozenie] {url}: {e}")
        return hit[1] if hit else None


def layout_for(layouts, members=None):
    """Zluci rozlozenia vsetkych poschodi vozna; None, ak niektore nie je dostupne."""
    if not layouts:
        return None
    out = {"singles": set(), "table": set(), "tables_found": 0}
    for url in layouts:
        raw = get_layout(url)
        if raw is None:
            return None
        res = analyze_raw(raw, members)
        out["singles"] |= res["singles"]
        out["table"] |= res["table"]
        out["tables_found"] += res["tables_found"]
    return out


# --------------------------------------------------------------------- stav
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        return {}, {}
    if not isinstance(data, dict):
        return {}, {}
    return data.get("watches", {}), data.get("routes", {})


def save_state(watches_state, routes_state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"watches": watches_state, "routes": routes_state}, f,
                  indent=1, sort_keys=True, ensure_ascii=False)


# ------------------------------------------------------------------ kontrola
def _fmt(seats):
    return ", ".join(str(s) for s in sorted(seats))


def _car_key(c):
    return (len(str(c)), str(c))


def relevant(w, info):
    """Vrati (rel, nezname, meta): rel = {vozen: set(sledovanych volnych sedadiel)};
    nezname = vozne, ktorych rozlozenie sa nepodarilo nacitat (rezim singles);
    meta = {vozen: {"allowed": sedadla, "table": sedadla pri stole, "tables_found": n}}."""
    rel, unknown, meta = {}, set(), {}
    if w["mode"] == "seats":
        for car, seats in w["seats"].items():
            rel[car] = (info.get(car) or {}).get("free", set()) & seats
    elif w["mode"] == "singles":
        for car, d in info.items():
            if w["cars"] is not None and car not in w["cars"]:
                continue
            if not d["has_class"]:
                continue
            lay = layout_for(d["layouts"], d["all"] | d["free"])
            if lay is None:
                unknown.add(car)
                continue
            table = lay["table"] - w["include"].get(car, set())
            allowed = (lay["singles"] - table) - w["exclude"].get(car, set())
            meta[car] = {"allowed": allowed, "table": table, "tables_found": lay["tables_found"]}
            rel[car] = d["free"] & allowed
    else:
        for car, d in info.items():
            if w["cars"] is None or car in w["cars"]:
                rel[car] = d["free"]
    return rel, unknown, meta


def _mode_text(w):
    return {"all": "všetky miesta", "seats": "vybrané sedadlá",
            "singles": "samostatné sedadlá (automaticky z rozloženia vozňa)"}[w["mode"]]


def describe(w, rel, info, unknown, meta):
    lines = [f"Trieda: {w['class_label']} · režim: {_mode_text(w)}",
             "Vozne v spoji: " + ", ".join(f"{c} ({car_type(info[c]['classes'])})"
                                           for c in sorted(info, key=_car_key))]
    now = sorted(((c, s) for c, s in rel.items() if s), key=lambda x: _car_key(x[0]))
    if w["mode"] == "all":
        lines.append("Teraz nie je voľné žiadne miesto." if not now else
                     "Voľné miesta: " + ", ".join(f"vozeň {c}: {len(s)}" for c, s in now))
    else:
        lines.append("Žiadne sledované sedadlo nie je teraz voľné." if not now else
                     "Voľné už teraz: " + "; ".join(f"vozeň {c}: {_fmt(s)}" for c, s in now))
    if w["mode"] == "singles" and meta:
        for c in sorted(meta, key=_car_key):
            m = meta[c]
            lines.append(f"Vozeň {c} – sledované samostatné sedadlá: {_fmt(m['allowed']) or '-'}"
                         + (f"; pri stole vynechané: {_fmt(m['table'])}" if m["table"] else ""))
        if all(m["tables_found"] == 0 for m in meta.values()):
            lines.append("Pozor: v rozložení sa nenašli stoly, sedadlá pri stole sa preto nevynechávajú "
                         "(vynechať ich môžete ručne cez \"exclude\").")
    if unknown:
        lines.append("Rozloženie sa nepodarilo načítať pre vozne: " +
                     ", ".join(str(c) for c in sorted(unknown, key=_car_key)))
    return "\n".join(lines)


def short(w, rel):
    if w["mode"] == "all":
        return {str(c): len(s) for c, s in rel.items()}
    return {str(c): sorted(s) for c, s in rel.items()}


def _sold_out(w, st, force=False):
    """Trieda je vypredana: pri novom spoji sa to oznami raz (bez pingu), stav sa nastavi na
    "nic volne", takze prve uvolnene miesto prinesie upozornenie s pingom. Vozne spoja sa zistia
    cez inu triedu (kvoli upozorneniu na novy vozen)."""
    fresh = force or st is None or st.get("signature") != w["signature"]
    info = None
    for key in CLASS_SHORT:
        if key == w["class_key"]:
            continue
        try:
            data = fetch(w, key)
        except Exception:
            continue
        if data:
            info, _ = parse(data, key)
            if info:
                break
    if fresh:
        lines = [f"Trieda: {w['class_label']} · režim: {_mode_text(w)}",
                 "Trieda je teraz pre tento spoj vypredaná (RegioJet: sedadlá už nie sú k dispozícii). "
                 "Sledujem ďalej a ozvem sa hneď, ako sa uvoľní miesto."]
        if info:
            lines.insert(1, "Vozne v spoji: " + ", ".join(
                f"{c} ({car_type(info[c]['classes'])})" for c in sorted(info, key=_car_key)))
        notify(f"{w['name']}: sledovanie spustené", "\n".join(lines), w["link"], ping=False)
        state = {"signature": w["signature"], "free": {}, "warned_class": False, "warned_layout": []}
    else:
        state = dict(st)
        state["free"] = {}
    state["sold_out"] = True
    print(f"[{w['name']}] trieda je vypredaná.")
    return state, info


def check_watch(w, st, force=False):
    """Jedna kontrola jedneho spoja. st = predchadzajuci stav (alebo None).
    force=True: spoj sa berie ako novy (sprava "sledovanie spustene" + ping, ak je nieco volne).
    Vrati (novy_stav, info_o_vozňoch alebo None)."""
    name = w["name"]
    data = fetch(w)
    if data is None:
        return _sold_out(w, st, force)
    info, seen = parse(data, w["class_key"])
    if not info:
        # ziadne vozne v odpovedi (napr. trieda je vypredana alebo v spoji nie je): oznami sa raz
        # a sleduje sa dalej; ked sa miesto objavi, pride upozornenie ako na nove volne miesto
        if force or st is None or st.get("signature") != w["signature"]:
            notify(f"{name}: sledovanie spustené",
                   f"Trieda: {w['class_label']} · režim: {_mode_text(w)}\n"
                   "RegioJet teraz nevracia pre tento spoj a triedu žiadne vozne ani miesta "
                   "(trieda je pravdepodobne vypredaná alebo ju vlak nemá). Sledujem ďalej a ozvem sa, "
                   "keď sa niečo uvoľní.", w["link"], ping=False)
            return {"signature": w["signature"], "free": {}, "warned_class": False,
                    "warned_layout": []}, None
        print(f"[{name}] prázdna odpoveď, stav sa nemení.")
        return st, None
    fresh = force or st is None or st.get("signature") != w["signature"]
    old = {} if fresh else st
    rel, unknown, meta = relevant(w, info)
    free_state = {str(c): sorted(s) for c, s in rel.items()}
    for c in unknown:   # rozlozenie sa nepodarilo nacitat: stav vozna ostane, nealertuje sa
        if str(c) in old.get("free", {}):
            free_state[str(c)] = old["free"][str(c)]
    state = {
        "signature": w["signature"],
        "free": free_state,
        "warned_class": old.get("warned_class", False),
        "warned_layout": [c for c in old.get("warned_layout", []) if int(c) in unknown],
    }

    if seen and w["class_key"] not in seen and not state["warned_class"]:
        notify(f"{name}: trieda sa v spoji nenašla",
               f'Kľúč triedy "{w["class_key"]}" sa v odpovedi nevyskytuje (nájdené: {", ".join(sorted(seen))}). '
               f"Skontrolujte kľúč v classes.json (zistíte ho z odkazu: seatClassKey=...).",
               w["link"], ping=False)
        state["warned_class"] = True

    for c in sorted(unknown, key=_car_key):
        if str(c) not in state["warned_layout"]:
            notify(f"{name}: rozloženie vozňa {c} sa nepodarilo načítať",
                   "Samostatné sedadlá v tomto vozni sa zatiaľ nesledujú (skript to skúša ďalej). "
                   "Ak sa to opakuje, spustite --discover a pošlite výpis.", w["link"], ping=False)
            state["warned_layout"].append(str(c))

    if fresh:
        notify(f"{name}: sledovanie spustené", describe(w, rel, info, unknown, meta), w["link"], ping=False)
        now = sorted(((c, s) for c, s in rel.items() if s), key=lambda x: _car_key(x[0]))
        if now:
            notify(f"{name}: voľné už teraz!",
                   "; ".join(f"vozeň {c}: {_fmt(s) if len(s) <= 15 else str(len(s)) + ' miest'}"
                             for c, s in now), w["link"], ping=True)
    else:
        if old.get("sold_out"):
            # trieda bola vypredana a je znova dostupna: oznam sledovane sedadla (v odpovedi uz su data)
            notify(f"{name}: trieda je opäť dostupná", describe(w, rel, info, unknown, meta),
                   w["link"], ping=False)
        for car, seats in sorted(rel.items(), key=lambda x: _car_key(x[0])):
            new = seats - set(old.get("free", {}).get(str(car), []))
            if new:
                notify(f"{name}: uvoľnené miesto!", f"Vozeň {car}: uvoľnilo sa {_fmt(new)}",
                       w["link"], ping=True)

    print(f"OK [{name}] {short(w, rel)}")
    return state, info


def run_check(cache):
    """Jedna kontrola vsetkych spojov. Vrati (pocet_pokusov, pocet_uspechov)."""
    errors = []
    try:
        watches, errors = build_watches()
        cache["watches"] = watches
    except ConfigError as e:
        errors = [str(e)]
        watches = cache.get("watches")
    msg = "\n".join(errors)
    if msg and cache.get("err") != msg:
        notify("Chyba v konfigurácii", msg + "\n(chybné spoje sa preskakujú, ostatné bežia ďalej)", ping=False)
    cache["err"] = msg
    if watches is None:
        raise ConfigError(msg or "konfiguracia sa nenacitala")

    wstate, rstate = load_state()
    started = cache.setdefault("started", set())   # spoje, ktore uz boli v tomto behu oznamene
    new_w, new_r = {}, {}
    routes = {}      # kluc spoja -> {"info", "alert", "link", "names"}
    attempted = ok = 0
    for w in watches:
        attempted += 1
        old = wstate.get(w["name"])
        rkey = f"{w['route']}|{w['frm']}|{w['to']}"
        entry = routes.setdefault(rkey, {"info": None, "alert": False, "link": w["link"], "names": []})
        entry["names"].append(w["name"])
        entry["alert"] = entry["alert"] or w["alert_new_car"]
        try:
            res, info = check_watch(w, old, force=cache.get("announce", False) and w["name"] not in started)
            started.add(w["name"])
            if info:
                entry["info"] = info
            ok += 1
        except Exception as e:
            print(f"[{w['name']}] chyba: {e}")
            res = old
        if res is not None:
            new_w[w["name"]] = res

    # novy vozen: raz za spoj, bez ohladu na sledovanu triedu
    for rkey, e in routes.items():
        old_r = rstate.get(rkey)
        if e["info"] is None:
            if old_r:
                new_r[rkey] = old_r
            continue
        by_str = {str(c): d for c, d in e["info"].items()}
        known = set(old_r["known_cars"]) if old_r else None
        if known is not None and e["alert"]:
            for car in sorted(set(by_str) - known, key=lambda x: (len(x), x)):
                typ = car_type(by_str[car]["classes"])
                notify(f"NOVÝ VOZEŇ {car} v spoji: {typ}",
                       f"Spoj: {', '.join(e['names'])}\nTyp vozňa: {typ}\n"
                       "Vozne v spoji teraz: " + ", ".join(
                           f"{c} ({car_type(by_str[c]['classes'])})" for c in sorted(by_str, key=lambda x: (len(x), x))),
                       e["link"], ping=True)
        new_r[rkey] = {"known_cars": sorted(set(by_str) | (known or set()), key=lambda x: (len(x), x))}
    save_state(new_w, new_r)
    return attempted, ok


def once():
    try:
        attempted, ok = run_check({})
    except Exception as e:
        print("Chyba:", e)
        sys.exit(1)
    if attempted == 0:
        print("Ziadne aktivne spoje v config.json.")
    elif ok == 0:
        sys.exit(1)


def loop(duration, interval):
    """Opakuje kontrolu kazdych `interval` sekund, spolu najviac `duration` sekund."""
    start = time.time()
    # pri starte behu sa kazdy spoj oznami ("sledovanie spustene" + ping, ak je nieco volne), ak
    # ANNOUNCE_START=1 (predvolene); workflow to vypina pri automatickom retazeni behov
    cache, good = {"announce": os.environ.get("ANNOUNCE_START", "1") == "1"}, 0

    def stopped(signum, frame):
        # rucne zrusenie behu (GitHub posle SIGINT, potom SIGTERM) alebo Ctrl+C
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        notify("Sledovanie zastavené",
               "Beh sledovania bol zastavený (zrušený ručne alebo ho ukončil GitHub). "
               "Ak to nebolo zámerne, spustite workflow znova cez Run workflow.",
               ping=False, timeout=5)
        sys.exit(130)

    if os.environ.get("GITHUB_ACTIONS") != "true":
        # lokalne (Ctrl+C); v GitHub Actions to oznami samostatny krok workflowu (if: cancelled())
        signal.signal(signal.SIGINT, stopped)
        signal.signal(signal.SIGTERM, stopped)
    while True:
        try:
            attempted, ok = run_check(cache)
            if attempted == 0:
                print("Ziadne aktivne spoje v config.json.")
            if attempted == 0 or ok > 0:
                good += 1
        except Exception as e:
            print("Chyba:", e)
        if time.time() - start + interval > duration:
            break
        time.sleep(interval)
    if good == 0:
        sys.exit(1)


# ------------------------------------------------------------ pomocne rezimy
def check_config():
    try:
        watches, errors = build_watches()
    except ConfigError as e:
        print("CHYBA:", e)
        sys.exit(1)
    for w in watches:
        if w["mode"] == "seats":
            what = "vybrané sedadlá " + str({c: sorted(v) for c, v in w["seats"].items()})
        elif w["mode"] == "singles":
            what = "samostatné sedadlá (automaticky)"
            if w["exclude"]:
                what += f", ručne vynechané {({c: sorted(v) for c, v in w['exclude'].items()})}"
            if w["include"]:
                what += f", vynútené {({c: sorted(v) for c, v in w['include'].items()})}"
        else:
            what = "všetky miesta" + (f" (vozne {sorted(w['cars'])})" if w["cars"] else "")
        print(f"OK  {w['name']}: trieda {w['class_label']} [{w['class_key']}], {what}, "
              f"route {w['route']}, {w['frm']} -> {w['to']}")
    for e in errors:
        print("CHYBA", e)
    print(f"\nAktívnych spojov: {len(watches)}, chýb: {len(errors)}")
    sys.exit(1 if errors else 0)


def discover():
    """Vypise vozne, voľne sedadla a rozpoznanie jednotiek/stolov; ulozi SVG rozlozenia."""
    watches, errors = build_watches()
    for e in errors:
        print("CHYBA", e)
    for w in watches:
        print(f"\n=== {w['name']} (trieda {w['class_label']}, kľúč {w['class_key']}) ===")
        data = fetch(w)
        if data is None:
            print("Trieda je pre tento spoj vypredaná (RegioJet: sedadlá už nie sú k dispozícii).")
            continue
        info, seen = parse(data, w["class_key"])
        print("Triedy vo vozňoch:", ", ".join(sorted(seen)) or "(API ich neuviedlo)")
        try:
            v0 = data[0]["vehicles"][0]
            print("Kľúče vozňa:", ", ".join(sorted(v0)))
            print("Kľúče poschodia:", ", ".join(sorted(v0["decks"][0])))
        except Exception:
            pass
        safe = re.sub(r"[^A-Za-z0-9]+", "_", w["name"]).strip("_")
        for car in sorted(info, key=_car_key):
            d = info[car]
            print(f"\nVozeň {car}: {car_type(d['classes'])}; sledovaná trieda: "
                  f"{'áno' if d['has_class'] else 'NIE'}; voľné: {_fmt(d['free']) if d['free'] else '-'}")
            if not d["layouts"]:
                print("   rozloženie: odpoveď neobsahuje layoutURL")
            for i, url in enumerate(d["layouts"], 1):
                print("   rozloženie:", url)
                try:
                    r = requests.get(url, headers={"user-agent": HEADERS["user-agent"]}, timeout=20)
                    r.raise_for_status()
                    fn = f"layout_{safe}_vozen{car}_{i}.svg"
                    with open(fn, "w", encoding="utf-8") as f:
                        f.write(r.text)
                    res = analyze_layout(r.text, d["all"] | d["free"])
                    allowed = res["singles"] - res["table"]
                    print(f"   uložené do {fn}; sedadiel v rozložení: {res['seats']}, "
                          f"ulička pri x={res['aisle']:.0f}, rozpoznaných stolov: {res['tables_found']}")
                    print(f"   samostatné sedadlá (aj obsadené): {_fmt(res['singles'])}")
                    print(f"   z nich pri stole (vynechané): {_fmt(res['table']) or '-'}")
                    print(f"   sledované samostatné sedadlá: {_fmt(allowed) or '-'}")
                    print(f"   z toho voľné teraz: {_fmt(d['free'] & allowed) or '-'}")
                    if res["tables_found"] == 0:
                        print("   POZOR: stoly sa v rozložení nenašli, pošlite súbor "
                              f"{fn} na doladenie rozpoznávania.")
                except Exception as e:
                    print("   chyba:", e)


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--check-config" in args:
        check_config()
    elif "--test" in args:
        notify("Test", "Testovacia správa z regiojet_watch.py - upozornenia fungujú.")
    elif "--discover" in args:
        discover()
    elif "--loop" in args:
        i = args.index("--loop")
        loop(int(args[i + 1]), int(args[i + 2]))
    elif "--once" in args:
        once()
    else:
        loop(float("inf"), INTERVAL_SECONDS)
