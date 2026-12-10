"""Sestaví JSON soubory stanic z Excelu 'Přípoje mezi vlaky osobní dopravy'.

Použití:  python tools/build_json.py Pripoje_2026.xlsx data/
"""
import json, os, re, sys, datetime
from collections import OrderedDict

sys.path.insert(0, os.path.dirname(__file__))
from xlsx_reader import load_workbook, sheet_grid, norm_space
from parse_rules import (_timetable_start as timetable_start, parse_selector, parse_wait, parse_part_a, parse_part_b, parse_validity,
                         slugify, clean, DAY_KEYS)

SCHEMA_VERSION = "1.0"
OVERRIDES = json.load(open(os.path.join(os.path.dirname(__file__), "overrides.json"), encoding="utf-8"))
PARTB_MANUAL = json.load(open(os.path.join(os.path.dirname(__file__), "partb_manual.json"), encoding="utf-8"))
try:
    ANCHORS = json.load(open(os.path.join(os.path.dirname(__file__), "manual_anchors.json"), encoding="utf-8"))["anchors"]
except Exception:
    ANCHORS = {}
USED_MANUAL = set()
BUILD_YEAR = None          # rok jízdního řádu právě zpracovávané pomůcky
BASE_YEAR = 2026           # ruční opravy bez přípony „@rok“ vznikly pro pomůcku JŘ 2026


def _key_year(k):
    """„praha-hl-n:b:10@2027“ -> ("praha-hl-n:b:10", 2027); klíč bez přípony patří k JŘ 2026,
    ale použije se i v dalších letech, pokud se text v Excelu nezměnil."""
    base, _, y = k.partition("@")
    return base, (int(y) if y else BASE_YEAR)


def _key_applies(k):
    base, y = _key_year(k)
    return y == BASE_YEAR or BUILD_YEAR is None or y == BUILD_YEAR


def _norm_txt(t):
    return re.sub(r"\s+", " ", (t or "")).strip().lower()


def find_manual_partab(station_id, part, row, text):
    """Ruční převod textu části A/B: podle textu (kotvy), jinak podle čísla řádku."""
    key = f"{station_id}:{part}:{row}"
    cands = [k for k in PARTB_MANUAL if k.startswith(f"{station_id}:{part}:") and _key_applies(k) and isinstance(ANCHORS.get(k), str)
             and _norm_txt(ANCHORS[k]) == _norm_txt(text)]
    if cands:
        # přednost má oprava pro právě zpracovávaný rok, pak ta se stejným číslem řádku
        cands.sort(key=lambda k: (_key_year(k)[1] != BUILD_YEAR, _key_year(k)[0] != key))
        k = cands[0]
        USED_MANUAL.add(k)
        return PARTB_MANUAL[k]
    if key in PARTB_MANUAL and key not in ANCHORS:
        USED_MANUAL.add(key)
        return PARTB_MANUAL[key]
    return None


def _override_key(station_id, rule, field):
    """Klíč ruční opravy pro řádek části C – podle textu pole (kotvy), jinak podle čísla řádku."""
    r = rule["source_row"]
    want = rule["connecting_train" if field == "_rule" else field]["text"]
    cands = []
    for k in OVERRIDES:
        base = _key_year(k)[0]
        if not base.startswith(station_id + ":") or not base.endswith(":" + field) or not _key_applies(k):
            continue
        a = ANCHORS.get(k)
        if isinstance(a, dict) and _norm_txt(a["text"]) == _norm_txt(rule[a["field"]]["text"]):
            cands.append(k)
    exact = f"{station_id}:{r}:{field}"
    if cands:
        cands.sort(key=lambda k: (_key_year(k)[1] != BUILD_YEAR, _key_year(k)[0] != exact))
        return cands[0]
    if exact in OVERRIDES and exact not in ANCHORS:
        return exact
    return None


def apply_overrides(station_id, rule):
    k = _override_key(station_id, rule, "_rule")
    if k:
        USED_MANUAL.add(k)
        rule.update(OVERRIDES[k])
    for f in ("waiting_train", "connecting_train"):
        k = _override_key(station_id, rule, f)
        if k:
            USED_MANUAL.add(k)
            text = rule[f]["text"]
            marks = rule[f].get("footnote_marks")
            rule[f] = OrderedDict(text=text, **({"footnote_marks": marks} if marks else {}), **OVERRIDES[k], parse="manual")
    return rule


SECTION_RE = re.compile(r"^(?:vlaky\s+(?:[\wÁ-ž]+\s+)?)?(?:ve\s+|ze\s+)?směru?\s+\S", re.I)


def classify_single(text):
    t = text.strip()
    if not t:
        return "blank"
    if t.startswith("*"):
        return "footnote"
    if re.match(r"^Zpracoval|^Za Správu železnic", t):
        return "signature"
    if re.match(r"^Pokračování čekacích dob", t):
        return "continuation"
    if re.match(r"^platí základní čekací doby\.?$", t, re.I):
        return "basic_wait_times"
    if re.match(r"^Vlaky nejsou přípojem\.?$", t, re.I):
        return "no_connections"
    if SECTION_RE.match(t) and len(t) <= 110:
        return "section"
    return "note"


def section_direction(title):
    m = re.search(r"směru?\s+(.+?)(?:\s*\((.*)\))?$", title)
    if not m:
        return None, None
    return clean(m.group(1)), (clean(m.group(2)) if m.group(2) else None)


def variant_from_sheet(name):
    n = name.strip()
    m = re.search(r"\s+(do|od)\s+(\d{1,2})\.\s*(\d{1,2})\.?$", n)
    if m:
        return n[: m.start()].strip(), f"{m.group(1)} {int(m.group(2))}.{int(m.group(3))}.", m
    m = re.search(r"\s+(MIMO|SEZ)$", n)
    if m:
        return n[: m.start()].strip(), m.group(1), None
    return n, None, None


def header_row(g):
    """Řádek s nadpisem „Čekací doby pro stanici“ (obvykle 1, v některých listech posunutý); None = prázdný list."""
    for r in sorted(g)[:8]:
        if g[r][0].effective.strip().startswith("Čekací doby"):
            return r
    return None


def build_sheet(ws, year_hint=None):
    g = sheet_grid(ws)
    h = header_row(g) or 1
    vrow = h + 2
    if year_hint is None:
        m = re.search(r"JŘ\s*(\d{4})", g[vrow][0].effective if vrow in g else "")
        year_hint = int(m.group(1)) if m else datetime.date.today().year
    review = []
    station_cell = g.get(h + 1, [None])[0]
    station_name = clean(station_cell.effective) if station_cell else ws.title.strip()
    base_name, variant, vm = variant_from_sheet(ws.title)
    validity = parse_validity(g[vrow][0].effective if vrow in g else "", year_hint)
    if vm:
        d, mth = int(vm.group(2)), int(vm.group(3))
        start = timetable_start(year_hint)
        iso = f"{year_hint - 1 if (mth == 12 and d >= start.day) else year_hint}-{mth:02d}-{d:02d}"
        if vm.group(1) == "do":
            validity["valid_to"] = iso
        else:
            if not validity["valid_from"] or validity["valid_from"] < iso:
                validity["valid_from"] = iso
    if variant in ("MIMO", "SEZ"):
        validity["season_variant"] = {"MIMO": "mimo sezónu", "SEZ": "v sezóně"}[variant]
        if variant == "MIMO" and not validity.get("periods") and validity["valid_from"]:
            # list uvádí jen začátek platnosti po sezóně; předpokládá se platnost i od začátku JŘ do sezóny
            start = timetable_start(year_hint)
            end = timetable_start(year_hint + 1) - datetime.timedelta(days=1)
            before = datetime.date.fromisoformat(validity["valid_from"]) - datetime.timedelta(days=1)
            if before >= start:
                # konec období před sezónou se upřesní podle listu SEZ v main() (den před začátkem sezóny)
                validity["periods"] = [{"from": start.isoformat(), "to": before.isoformat()},
                                       {"from": validity["valid_from"], "to": end.isoformat()}]
                validity["assumed_before_season"] = True

    station = OrderedDict()
    station_id = slugify(ws.title.strip())
    station["schema_version"] = SCHEMA_VERSION
    station["id"] = station_id
    station["station"] = base_name if variant else station_name
    station["sheet_name"] = ws.title
    station["variant"] = variant
    station["validity"] = validity
    station["part_a"] = []
    station["part_b"] = []
    station["part_c"] = {"sections": []}
    station["footnotes"] = OrderedDict()
    station["notes"] = []
    station["signatures"] = []

    part = None
    section = None
    rule_no = 0
    last_footnote = None

    def new_section(title, row):
        nonlocal section
        direction, detail = section_direction(title) if title else (None, None)
        section = OrderedDict(title=title, direction=direction)
        if detail:
            section["direction_detail"] = detail
        section["source_row"] = row
        section["basic_wait_times_only"] = False
        section["rules"] = []
        section["notes"] = []
        station["part_c"]["sections"].append(section)
        return section

    for r in sorted(g):
        cells = g[r]
        a = cells[0]
        t = a.effective
        if r <= vrow:
            continue
        if t.startswith("Část A"):
            part = "A"; continue
        if t.startswith("Část B"):
            part = "B"; continue
        if t.startswith("Část C"):
            part = "C"; continue
        if part in ("A", "B"):
            if a.empty:
                continue
            item = OrderedDict(text=t, source_row=r)
            if a.changed:
                item["change"] = a.change_info()
            if a.fully_struck:
                item["status"] = "cancelled"
                item["text"] = a.original
            parsed = (parse_part_a if part == "A" else parse_part_b)(t if not a.fully_struck else a.original)
            manual = find_manual_partab(station_id, part.lower(), r, item["text"])
            if manual:
                parsed = {"type": "rule_set", "source": "manual", "rules": manual}
            item["structured"] = parsed
            if (parsed.get("type") == "text" or parsed.get("parse") == "partial") and not parsed.get("additional_text"):
                review.append({"where": f"part_{part.lower()}", "row": r, "issue": "Text nebyl plně strukturován – zpracovat ručně.", "text": item["text"]})
            station["part_a" if part == "A" else "part_b"].append(item)
            continue
        if part != "C":
            continue
        # header rows (také opakované na dalších stránkách)
        if t.startswith("má vlak"):
            continue
        if a.empty and cells[2].effective in ("⚒", "") and cells[3].effective in ("⑥", "") and cells[4].effective in ("†", "") and cells[1].empty:
            if not (cells[2].empty and cells[3].empty and cells[4].empty) or True:
                continue
        single = all(c.empty for c in cells[1:5])
        if single:
            if a.empty:
                continue
            kind = classify_single(t if not a.fully_struck else a.original)
            if kind == "section":
                new_section(t if not a.fully_struck else a.original, r)
                if a.fully_struck:
                    section["status"] = "cancelled"
                continue
            if kind == "continuation" or kind == "blank":
                continue
            if kind == "signature":
                station["signatures"].append(t); continue
            if kind == "footnote":
                txt = t if not a.fully_struck else a.original
                m = re.match(r"^(\*+)\s*(.*)$", txt)
                station["footnotes"][m.group(1)] = OrderedDict(text=clean(m.group(2)))
                if a.changed:
                    station["footnotes"][m.group(1)]["change"] = a.change_info()
                if a.fully_struck:
                    station["footnotes"][m.group(1)]["status"] = "cancelled"
                last_footnote = m.group(1)
                continue
            if kind in ("basic_wait_times", "no_connections"):
                if section is None:
                    new_section(None, r)
                if kind == "basic_wait_times":
                    section["basic_wait_times_only"] = True if not section["rules"] else section["basic_wait_times_only"]
                    if section["rules"]:
                        section["notes"].append({"text": t})
                else:
                    section["no_connections"] = True
                continue
            # obecná poznámka / pokyn
            note = OrderedDict(text=t if not a.fully_struck else a.original)
            if a.changed:
                note["change"] = a.change_info()
            if a.fully_struck:
                note["status"] = "cancelled"
            if section is not None:
                note["after_section"] = section["title"]
            station["notes"].append(note)
            continue

        # ------------------------------------------------------- řádek tabulky
        if all(c.from_merge for c in cells[:5] if not c.empty):
            continue  # pokračování svisle sloučeného řádku – nejde o samostatnou vazbu
        if section is None:
            new_section(None, r)
        b = cells[1]
        row_cells = [c for c in cells[:5] if not c.empty]
        row_cancelled = all(c.fully_struck for c in row_cells)
        rule_no += 1
        rule = OrderedDict()
        rule["id"] = f"{station_id}-{rule_no:03d}"
        rule["source_row"] = r
        rule["status"] = "cancelled" if row_cancelled else "active"
        use = (lambda c: c.original) if row_cancelled else (lambda c: c.effective)
        rule["waiting_train"] = parse_selector(use(a), "waiting")
        rule["connecting_train"] = parse_selector(use(b), "connecting")
        # prázdná buňka vlaku pod vyplněným řádkem téže sekce = platí totéž co v řádku nad (nesloučená buňka)
        prev = section["rules"][-1] if section["rules"] else None
        for k, c in (("waiting_train", a), ("connecting_train", b)):
            if c.empty and prev is not None and prev[k].get("text"):
                rule[k] = OrderedDict(prev[k])
                rule[k]["inherited_from_row"] = prev["source_row"]
                rule[k]["note"] = f"V podkladu prázdné – převzato z řádku {prev['source_row']} nad ním."
        wait = OrderedDict()
        for key, c in zip(DAY_KEYS, cells[2:5]):
            wait[key] = parse_wait(use(c), c.empty or (not row_cancelled and c.effective == ""))
        rule["wait"] = wait
        changes = OrderedDict()
        for key, c in zip(["waiting_train", "connecting_train"] + DAY_KEYS, cells[:5]):
            if c.changed and not row_cancelled:
                changes[key] = c.change_info()
        if changes:
            rule["changes"] = changes
        if row_cancelled:
            rule["note"] = "Řádek je v podkladu celý přeškrtnutý – vazba byla změnou zrušena, neuplatňuje se."
        apply_overrides(station_id, rule)
        # review
        if rule["status"] == "active":
            for k in ("waiting_train", "connecting_train"):
                if rule[k]["parse"] not in ("full", "manual"):
                    review.append({"where": rule["id"], "row": r, "field": k, "issue": "Selektor vlaků nebyl plně rozpoznán.", "text": rule[k]["text"]})
            for k, w in wait.items():
                if w["kind"] == "text":
                    review.append({"where": rule["id"], "row": r, "field": f"wait.{k}", "issue": "Prázdná nebo nerozpoznaná čekací doba." if w["kind"] == "empty" else "Nerozpoznaná čekací doba.", "text": w["raw"]})
        section["rules"].append(rule)

    # sekce bez řádků a bez příznaku
    # kontrola, že odkazované poznámky existují
    for sec in station["part_c"]["sections"]:
        for rule in sec["rules"]:
            marks = set(rule["waiting_train"].get("footnote_marks", []) + rule["connecting_train"].get("footnote_marks", []))
            for w in rule["wait"].values():
                marks |= set(w.get("footnote_marks", []))
                for v in w.get("variants", []):
                    marks.add(v["footnote_mark"])
            missing = [m for m in marks if m not in station["footnotes"]]
            if missing and rule["status"] == "active":
                review.append({"where": rule["id"], "issue": f"Odkaz na poznámku {', '.join(missing)}, která pod tabulkou chybí (může být uvedena jako běžná poznámka).", "text": ""})
    station["summary"] = OrderedDict(
        sections=len(station["part_c"]["sections"]),
        rules_active=sum(1 for s in station["part_c"]["sections"] for x in s["rules"] if x["status"] == "active"),
        rules_cancelled=sum(1 for s in station["part_c"]["sections"] for x in s["rules"] if x["status"] == "cancelled"),
        review_items=len(review),
    )
    station["review"] = review
    return station


def main(xlsx, outdir):
    wb = load_workbook(xlsx)
    sdir = os.path.join(outdir, "stations")
    os.makedirs(sdir, exist_ok=True)
    for f in os.listdir(sdir):                     # stanice, které v nové verzi nejsou, nesmí zůstat
        if f.endswith(".json"):
            os.remove(os.path.join(sdir, f))
    USED_MANUAL.clear()
    year = None
    for ws in wb.worksheets[1:6]:
        for rr in range(1, 7):
            m = re.search(r"JŘ\s*(\d{4})", str(ws.cell(rr, 1).value or ""))
            if m:
                year = int(m.group(1)); break
        if year:
            break
    year = year or datetime.date.today().year
    global BUILD_YEAR
    BUILD_YEAR = year
    index = []
    for ws in wb.worksheets:
        if ws.title.strip().lower() == "seznam":
            continue
        if header_row(sheet_grid(ws, max_col=1)) is None:      # prázdný / pomocný list (např. „List5“)
            continue
        st = build_sheet(ws, year)
        fn = f"stations/{st['id']}.json"
        with open(os.path.join(outdir, fn), "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
        index.append(OrderedDict(id=st["id"], station=st["station"], variant=st["variant"],
                                 valid_from=st["validity"]["valid_from"], valid_to=st["validity"]["valid_to"],
                                 **({"periods": st["validity"]["periods"]} if st["validity"].get("periods") else {}),
                                 file=fn, **st["summary"]))
    # seskupení variant
    stations = OrderedDict()
    for it in index:
        stations.setdefault(it["station"], []).append(it)
    # MIMO bez vlastního rozpisu období: platí od začátku JŘ do dne před sezónou (podle listu SEZ téže stanice)
    for name, files in stations.items():
        sez = [f for f in files if f["variant"] == "SEZ" and f["valid_from"]]
        for f in files:
            path = os.path.join(outdir, f["file"])
            st = json.load(open(path, encoding="utf-8"))
            if f["variant"] != "MIMO" or not st["validity"].pop("assumed_before_season", False):
                continue
            if sez:
                p0 = st["validity"]["periods"][0]
                cut = (datetime.date.fromisoformat(sez[0]["valid_from"]) - datetime.timedelta(days=1)).isoformat()
                if p0["from"] <= cut < p0["to"]:
                    p0["to"] = cut
            a, b = st["validity"]["periods"][0]["from"], st["validity"]["periods"][0]["to"]
            fa, fb = datetime.date.fromisoformat(a), datetime.date.fromisoformat(b)
            st["validity"]["note"] = (f"List uvádí jen začátek platnosti; předpokládá se platnost i před sezónou "
                                      f"({fa.day}. {fa.month}. {fa.year} – {fb.day}. {fb.month}. {fb.year}).")
            f["periods"] = st["validity"]["periods"]
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(st, fh, ensure_ascii=False, indent=2)
    out = OrderedDict(
        schema_version=SCHEMA_VERSION,
        source=OrderedDict(document=f"Přípoje mezi vlaky osobní dopravy {year}", issuer="Správa železnic, státní organizace",
                           timetable=f"JŘ {year}",
                           valid_from=timetable_start(year).isoformat(),
                           valid_to=(timetable_start(year + 1) - datetime.timedelta(days=1)).isoformat(),
                           source_file=os.path.basename(xlsx),
                           generated_at=datetime.datetime.now().isoformat(timespec="seconds")),
        station_count=len(stations), file_count=len(index),
        stations=[OrderedDict(station=k, slug=slugify(k), files=v) for k, v in sorted(stations.items(), key=lambda kv: kv[0])],
    )
    with open(os.path.join(outdir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    # souhrn položek k ruční revizi
    review = []
    for it in index:
        st = json.load(open(os.path.join(outdir, it["file"]), encoding="utf-8"))
        for r in st["review"]:
            review.append(OrderedDict(station=st["station"], file=it["file"], **r))
    for k in list(PARTB_MANUAL) + list(OVERRIDES):
        if k.startswith("_") or k in USED_MANUAL:
            continue
        if _key_year(k)[1] != BUILD_YEAR:
            continue           # oprava pro jiný rok – v této pomůcce se neočekává
        a = ANCHORS.get(k)
        review.append(OrderedDict(station=_key_year(k)[0].split(":")[0], file=None, where=k,
                                  issue="Ruční oprava nebyla použita – původní text v nové verzi Excelu nenalezen (změnil se nebo byl zrušen). Zkontrolovat tools/partb_manual.json / overrides.json.",
                                  text=(a if isinstance(a, str) else (a or {}).get("text", ""))))
    with open(os.path.join(outdir, "review.json"), "w", encoding="utf-8") as f:
        json.dump(OrderedDict(count=len(review), items=review), f, ensure_ascii=False, indent=2)
    print(f"{len(index)} souborů, {len(stations)} stanic")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
