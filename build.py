#!/usr/bin/env python3
"""coco-factbook build pipeline.

Turns the upstream factbook.json dataset (English, light HTML markup) into a
multilingual static JSON API served from GitHub:

    api/<lang>/<region>/<gec>.json     e.g. api/fr/europe/gm.json
    api/codes.json                     ISO2 -> region/gec mapping
    api/index.json                     languages + country list
    api/keys.json                      every unique field key in the data

Keys (the field labels, e.g. "Government", "Area") are kept identical across
all locales — only the `text` values are translated. Label translations are
applied client-side using api/keys.json as the reference list.

Steps (run `python3 build.py all` or each step individually):

    fetch       shallow-clone / update the factbook.json source repo
    transform   clean HTML, parse numbers, write the English api/en tree
    translate   translate api/en into target languages via LibreTranslate
    status      show source/output/translation-cache statistics

Translation requires a local LibreTranslate instance (default
http://localhost:5000). All translations are cached in cache/translations.sqlite
so the step is resumable and re-runs are cheap.
"""

import argparse
import hashlib
import html
import json
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE_DIR = ROOT / "source" / "factbook.json"
API_DIR = ROOT / "api"
CACHE_DB = ROOT / "cache" / "translations.sqlite"

FACTBOOK_REPO = "https://github.com/factbook/factbook.json.git"

# Path to the coco app's ISO2 -> factbook path mapping, used to generate
# api/codes.json. Optional: the step is skipped if the file is missing.
DEFAULT_CODES_DART = (
    ROOT.parent
    / "coco/lib/modules/country/data/api/factbook_codes.dart"
)

# Keys that are part of the API structure, never labels: their string values
# and everything below them must not be translated, and they are excluded from
# the api/keys.json overview. (Field-label keys are never translated either —
# they stay identical across locales — but they DO appear in keys.json.)
STRUCTURAL_KEYS = {"text", "parsed"}

_SNAKE_STRIP_RE = re.compile(r"[^a-z0-9]+")


def snake_key(key):
    """Normalise a field label into a stable snake_case identifier.

    Lower-cases, and collapses any run of non-alphanumeric characters (spaces,
    "-", punctuation) into a single underscore. e.g.
    "People and Society" -> "people_and_society",
    "GDP - per capita (PPP)" -> "gdp_per_capita_ppp".
    """
    return _SNAKE_STRIP_RE.sub("_", key.lower()).strip("_")


SOURCE_LANG = "en"
DEFAULT_TARGET_LANGS = ["fr", "es"]
DEFAULT_LT_URL = "http://localhost:5000"

# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------


def step_fetch(args):
    SOURCE_DIR.parent.mkdir(parents=True, exist_ok=True)
    if (SOURCE_DIR / ".git").exists():
        print(f"Updating {SOURCE_DIR} ...")
        subprocess.run(
            ["git", "-C", str(SOURCE_DIR), "pull", "--ff-only"], check=True
        )
    else:
        print(f"Cloning {FACTBOOK_REPO} (shallow) ...")
        subprocess.run(
            ["git", "clone", "--depth", "1", FACTBOOK_REPO, str(SOURCE_DIR)],
            check=True,
        )
    count = len(list(source_files()))
    print(f"Source ready: {count} country files.")


def source_files():
    """Yield (region, code, path) for every country JSON in the source repo."""
    if not SOURCE_DIR.exists():
        return
    for region_dir in sorted(SOURCE_DIR.iterdir()):
        if not region_dir.is_dir() or region_dir.name.startswith("."):
            continue
        for f in sorted(region_dir.glob("*.json")):
            yield region_dir.name, f.stem, f


# ---------------------------------------------------------------------------
# transform: HTML cleanup + number parsing
# ---------------------------------------------------------------------------

_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_P_CLOSE_RE = re.compile(r"</p>\s*", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACES_RE = re.compile(r"[ \t]+")
_NEWLINES_RE = re.compile(r"\n{3,}")


def clean_text(raw):
    """Strip the light HTML markup Factbook texts carry down to plain text.

    Mirrors the cleanup the coco app does client-side so the published API
    is already clean.
    """
    s = _BR_RE.sub("\n", raw)
    s = _P_CLOSE_RE.sub("\n\n", s)
    s = _TAG_RE.sub("", s)
    s = html.unescape(s)
    s = _SPACES_RE.sub(" ", s)
    s = _NEWLINES_RE.sub("\n\n", s)
    return s.strip()


_MAGNITUDE = {
    "thousand": 1_000,
    "million": 1_000_000,
    "billion": 1_000_000_000,
    "trillion": 1_000_000_000_000,
}

_NUM_RE = re.compile(
    r"^(?P<currency>\$)?(?P<num>-?[\d,]+(?:\.\d+)?)"
    r"(?:\s*(?P<mag>thousand|million|billion|trillion))?"
    r"\s*(?P<rest>[^();,\n]*)"
)
_YEAR_RE = re.compile(r"\((\d{4})(?:/\d{2})?(?:\s+est\.)?\)")
_MONTHS = {
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
}


def parse_numeric(text):
    """Best-effort extraction of a structured value from a Factbook text.

    Returns a dict like {"value": 357022, "unit": "sq km", "year": 2023}
    or None when the text doesn't start with a number we trust.
    """
    m = _NUM_RE.match(text.strip())
    if not m:
        return None
    rest = m.group("rest").strip()
    first_word = rest.split(" ", 1)[0].lower().rstrip(".") if rest else ""
    # "9 May 1945" is a date, "51 00 N" a coordinate — not a measurement.
    if first_word in _MONTHS or (rest and rest[0].isdigit()):
        return None
    value = float(m.group("num").replace(",", ""))
    if m.group("mag"):
        value *= _MAGNITUDE[m.group("mag")]
    parsed = {"value": int(value) if value == int(value) else value}
    unit = rest
    if unit.startswith("%"):
        unit = "%"
    if m.group("currency") and not unit:
        unit = "USD"
    if unit and len(unit) <= 40:
        parsed["unit"] = unit
    y = _YEAR_RE.search(text)
    if y:
        parsed["year"] = int(y.group(1))
    return parsed


def transform_node(node, add_parsed):
    """Recursively clean texts and attach parsed numbers to {"text": ...} maps."""
    if isinstance(node, str):
        return clean_text(node)
    if isinstance(node, list):
        return [transform_node(item, add_parsed) for item in node]
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            new_key = key if key in STRUCTURAL_KEYS else snake_key(key)
            if new_key and new_key != "text" and new_key in out:
                # Two distinct labels collapsed to the same snake_case key;
                # disambiguate so no data is lost.
                i = 2
                while f"{new_key}_{i}" in out:
                    i += 1
                print(f"  ! snake_case collision: {key!r} -> {new_key}_{i}")
                new_key = f"{new_key}_{i}"
            out[new_key] = transform_node(value, add_parsed)
        text = out.get("text")
        if add_parsed and isinstance(text, str) and "parsed" not in out:
            parsed = parse_numeric(text)
            if parsed:
                out["parsed"] = parsed
        return out
    return node


def country_name(data, fallback):
    """Pull the conventional short name out of a profile, if present."""
    try:
        name = data["government"]["country_name"]["conventional_short_form"][
            "text"
        ]
        if isinstance(name, str) and name and name.lower() != "none":
            return name
    except (KeyError, TypeError):
        pass
    return fallback


def step_transform(args):
    if not SOURCE_DIR.exists():
        sys.exit("Source not found — run `python3 build.py fetch` first.")
    out_root = API_DIR / SOURCE_LANG
    countries = []
    n = 0
    for region, code, path in source_files():
        with open(path, encoding="utf-8") as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError as e:
                print(f"  ! skipping {region}/{code}: invalid JSON ({e})")
                continue
        transformed = transform_node(data, add_parsed=not args.no_parse)
        dest = out_root / region / f"{code}.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            json.dump(transformed, f, ensure_ascii=False, indent=1)
        countries.append(
            {
                "path": f"{region}/{code}",
                "name": country_name(transformed, code.upper()),
            }
        )
        n += 1
        if n % 50 == 0:
            print(f"  {n} files transformed ...")
    print(f"Transformed {n} profiles -> {out_root}")
    write_codes(args.codes_dart)
    write_keys()
    write_index()


def write_codes(dart_path):
    dart_path = Path(dart_path)
    if not dart_path.exists():
        print(f"  ! {dart_path} not found — skipping api/codes.json")
        return
    text = dart_path.read_text(encoding="utf-8")
    pairs = re.findall(r"'([A-Z]{2})':\s*'([a-z0-9\-]+/[a-z]+)'", text)
    if not pairs:
        print("  ! no ISO2 mappings found in dart file — skipping codes.json")
        return
    API_DIR.mkdir(parents=True, exist_ok=True)
    with open(API_DIR / "codes.json", "w", encoding="utf-8") as f:
        json.dump(dict(sorted(pairs)), f, ensure_ascii=False, indent=1)
    print(f"Wrote api/codes.json ({len(pairs)} ISO2 mappings)")


def merge_keys(node, tree):
    """Merge the field-key hierarchy of `node` into `tree` (in place).

    `node` is already-transformed (snake_case) profile data. Each label key
    becomes a nested object mirroring the data structure; structural subtrees
    (text/parsed) are skipped, so data leaves end up as empty objects.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if key in STRUCTURAL_KEYS:
                continue
            merge_keys(value, tree.setdefault(key, {}))
    elif isinstance(node, list):
        for item in node:
            merge_keys(item, tree)


def sort_tree(tree):
    """Return `tree` with every level's keys sorted, recursively."""
    return {k: sort_tree(tree[k]) for k in sorted(tree)}


def write_keys():
    """Write api/keys.json: the merged key hierarchy across all of api/en.

    One entry per key, nested to mirror the data structure — an overview of
    every available field label, used client-side to translate the labels
    (which are kept identical, in snake_case, in the data itself).
    """
    en_root = API_DIR / SOURCE_LANG
    if not en_root.exists():
        return
    tree = {}
    for f in sorted(en_root.rglob("*.json")):
        with open(f, encoding="utf-8") as fh:
            merge_keys(json.load(fh), tree)
    tree = sort_tree(tree)

    def count(t):
        return len(t) + sum(count(v) for v in t.values())

    with open(API_DIR / "keys.json", "w", encoding="utf-8") as f:
        json.dump(tree, f, ensure_ascii=False, indent=1)
    print(f"Wrote api/keys.json ({count(tree)} unique keys)")


def write_index():
    """(Re)build api/index.json from whatever languages exist under api/."""
    languages = sorted(
        d.name
        for d in API_DIR.iterdir()
        if d.is_dir() and any(d.rglob("*.json"))
    )
    en_root = API_DIR / SOURCE_LANG
    countries = []
    for f in sorted(en_root.rglob("*.json")):
        with open(f, encoding="utf-8") as fh:
            data = json.load(fh)
        rel = f.relative_to(en_root).with_suffix("")
        countries.append(
            {"path": str(rel), "name": country_name(data, f.stem.upper())}
        )
    index = {"languages": languages, "countries": countries}
    with open(API_DIR / "index.json", "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)
    print(
        f"Wrote api/index.json ({len(countries)} countries, "
        f"languages: {', '.join(languages)})"
    )


# ---------------------------------------------------------------------------
# translate
# ---------------------------------------------------------------------------

_HAS_WORDS_RE = re.compile(r"[A-Za-z]{2,}")


def needs_translation(s):
    """Purely numeric/symbolic strings pass through untranslated."""
    return bool(_HAS_WORDS_RE.search(s))


def cache_connect():
    CACHE_DB.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(CACHE_DB)
    db.execute(
        "CREATE TABLE IF NOT EXISTS translations ("
        " hash TEXT NOT NULL, lang TEXT NOT NULL,"
        " src TEXT NOT NULL, dst TEXT NOT NULL,"
        " PRIMARY KEY (hash, lang))"
    )
    return db


def text_hash(s):
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def lt_request(url, path, payload):
    req = urllib.request.Request(
        f"{url.rstrip('/')}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.loads(resp.read().decode("utf-8"))


def lt_check(url, langs):
    """Verify the LibreTranslate server is up and supports the target langs."""
    try:
        req = urllib.request.Request(f"{url.rstrip('/')}/languages")
        with urllib.request.urlopen(req, timeout=10) as resp:
            available = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError) as e:
        sys.exit(
            f"Cannot reach LibreTranslate at {url} ({e}).\n"
            "Start it first, e.g.:\n"
            "  pip install libretranslate && "
            "libretranslate --load-only en,fr,es\n"
            "or:\n"
            "  docker run -p 5000:5000 libretranslate/libretranslate "
            "--load-only en,fr,es"
        )
    by_code = {l["code"]: l for l in available}
    src = by_code.get(SOURCE_LANG)
    if not src:
        sys.exit(f"LibreTranslate at {url} has no '{SOURCE_LANG}' model.")
    for lang in langs:
        if lang not in src.get("targets", []) and lang not in by_code:
            sys.exit(f"LibreTranslate at {url} cannot translate en -> {lang}.")


def lt_translate_batch(url, api_key, batch, target, retries=3):
    payload = {
        "q": batch,
        "source": SOURCE_LANG,
        "target": target,
        "format": "text",
    }
    if api_key:
        payload["api_key"] = api_key
    for attempt in range(1, retries + 1):
        try:
            result = lt_request(url, "/translate", payload)
            out = result["translatedText"]
            return out if isinstance(out, list) else [out]
        except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
            if attempt == retries:
                raise
            wait = 5 * attempt
            print(f"    ! translate failed ({e}), retrying in {wait}s ...")
            time.sleep(wait)


def collect_strings(node, inside_structural=False):
    """Yield every translatable string in a profile.

    Only `text` values and bare string content are translated; field-label
    keys are deliberately left out so they stay identical across locales.
    """
    if inside_structural:
        return
    if isinstance(node, list):
        for item in node:
            yield from collect_strings(item)
    elif isinstance(node, dict):
        for key, value in node.items():
            structural = key in STRUCTURAL_KEYS
            if key == "text" and isinstance(value, str):
                yield value
            else:
                yield from collect_strings(value, inside_structural=structural)
    elif isinstance(node, str):
        yield node


def translate_node(node, mapping, inside_structural=False):
    """Rebuild a profile with text values replaced via `mapping`.

    Keys are preserved verbatim so the structure is identical in every locale.
    """
    if inside_structural:
        return node
    if isinstance(node, list):
        return [translate_node(item, mapping) for item in node]
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            structural = key in STRUCTURAL_KEYS
            if key == "text" and isinstance(value, str):
                out[key] = mapping.get(value, value)
            else:
                out[key] = translate_node(
                    value, mapping, inside_structural=structural
                )
        return out
    if isinstance(node, str):
        return mapping.get(node, node)
    return node


def make_batches(strings, max_items, max_chars):
    batch, chars = [], 0
    for s in strings:
        if batch and (len(batch) >= max_items or chars + len(s) > max_chars):
            yield batch
            batch, chars = [], 0
        batch.append(s)
        chars += len(s)
    if batch:
        yield batch


def step_translate(args):
    en_root = API_DIR / SOURCE_LANG
    if not en_root.exists():
        sys.exit("api/en not found — run `python3 build.py transform` first.")
    langs = [l.strip() for l in args.langs.split(",") if l.strip()]
    lt_check(args.lt_url, langs)
    db = cache_connect()

    files = sorted(en_root.rglob("*.json"))
    if args.countries:
        wanted = {
            c.strip().replace("\\", "/") for c in args.countries.split(",")
        }
        files = [
            f
            for f in files
            if f.relative_to(en_root).with_suffix("").as_posix() in wanted
            or f.stem in wanted
        ]
        if not files:
            sys.exit(f"No files match --countries {args.countries}")

    for lang in langs:
        print(f"\n=== Translating en -> {lang} ({len(files)} files) ===")
        done = 0
        started = time.time()
        for f in files:
            rel = f.relative_to(en_root)
            dest = API_DIR / lang / rel
            if dest.exists() and not args.force:
                done += 1
                continue
            with open(f, encoding="utf-8") as fh:
                data = json.load(fh)

            strings = sorted(
                {s for s in collect_strings(data) if needs_translation(s)}
            )
            mapping = {}
            missing = []
            for s in strings:
                row = db.execute(
                    "SELECT dst FROM translations WHERE hash=? AND lang=?",
                    (text_hash(s), lang),
                ).fetchone()
                if row:
                    mapping[s] = row[0]
                else:
                    missing.append(s)

            for batch in make_batches(
                missing, args.batch_size, args.batch_chars
            ):
                translated = lt_translate_batch(
                    args.lt_url, args.api_key, batch, lang
                )
                if len(translated) != len(batch):
                    raise RuntimeError(
                        f"LibreTranslate returned {len(translated)} results "
                        f"for a batch of {len(batch)}"
                    )
                for src, dst in zip(batch, translated):
                    mapping[src] = dst
                    db.execute(
                        "INSERT OR REPLACE INTO translations VALUES (?,?,?,?)",
                        (text_hash(src), lang, src, dst),
                    )
                db.commit()

            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "w", encoding="utf-8") as fh:
                json.dump(
                    translate_node(data, mapping),
                    fh,
                    ensure_ascii=False,
                    indent=1,
                )
            done += 1
            elapsed = time.time() - started
            print(
                f"  [{done}/{len(files)}] {rel}  "
                f"({len(missing)} new strings, {elapsed:.0f}s elapsed)"
            )
        print(f"=> {lang}: {done}/{len(files)} files in api/{lang}/")

    write_index()
    db.close()


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def step_status(args):
    src = len(list(source_files()))
    print(f"source:  {src} country files" if src else "source:  not fetched")
    if API_DIR.exists():
        for d in sorted(API_DIR.iterdir()):
            if d.is_dir():
                print(f"api/{d.name}: {len(list(d.rglob('*.json')))} files")
    if CACHE_DB.exists():
        db = sqlite3.connect(CACHE_DB)
        rows = db.execute(
            "SELECT lang, COUNT(*) FROM translations GROUP BY lang"
        ).fetchall()
        for lang, count in rows:
            print(f"cache:   {count} cached strings for '{lang}'")
        db.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="step", required=True)

    sub.add_parser("fetch", help="clone/update the factbook.json source")

    p_transform = sub.add_parser(
        "transform", help="clean + parse numbers -> api/en"
    )
    p_translate = sub.add_parser(
        "translate", help="translate api/en via LibreTranslate"
    )
    p_all = sub.add_parser("all", help="fetch + transform + translate")
    sub.add_parser("status", help="show pipeline statistics")

    for p in (p_transform, p_all):
        p.add_argument(
            "--no-parse",
            action="store_true",
            help="don't attach parsed number fields",
        )
        p.add_argument(
            "--codes-dart",
            default=str(DEFAULT_CODES_DART),
            help="path to the coco app's factbook_codes.dart",
        )
    for p in (p_translate, p_all):
        p.add_argument(
            "--langs",
            default=",".join(DEFAULT_TARGET_LANGS),
            help="comma-separated target languages (default: fr,es)",
        )
        p.add_argument("--lt-url", default=DEFAULT_LT_URL)
        p.add_argument("--api-key", default=None)
        p.add_argument(
            "--countries",
            default=None,
            help="only translate these (comma-separated region/code or code)",
        )
        p.add_argument(
            "--force",
            action="store_true",
            help="re-write files that already exist in the target language",
        )
        p.add_argument("--batch-size", type=int, default=40)
        p.add_argument("--batch-chars", type=int, default=8000)

    args = parser.parse_args()
    if args.step == "fetch":
        step_fetch(args)
    elif args.step == "transform":
        step_transform(args)
    elif args.step == "translate":
        step_translate(args)
    elif args.step == "status":
        step_status(args)
    elif args.step == "all":
        step_fetch(args)
        step_transform(args)
        step_translate(args)


if __name__ == "__main__":
    main()
