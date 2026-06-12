# coco-factbook

Multilingual static JSON API for CIA World Factbook country profiles, built
for the **coco** app. It re-packages the public-domain
[factbook.json](https://github.com/factbook/factbook.json) dataset:

- **cleaned** — HTML tags/entities stripped at build time (no client-side cleanup needed)
- **enriched** — numeric texts get a machine-readable `parsed` sibling
  (`{"value": 643801, "unit": "sq km", "year": 2023}`)
- **translated** — French/Spanish (or any LibreTranslate language) generated
  locally with [LibreTranslate](https://github.com/LibreTranslate/LibreTranslate)

The output keeps the upstream structure (`text` leaves + nested maps), so any
client that reads factbook.json can read this API by swapping the base URL.

## API layout

```
api/
  index.json                # available languages + country list
  codes.json                # ISO2 -> region/gec-code path mapping
  en/<region>/<gec>.json    # cleaned + parsed English profiles
  fr/<region>/<gec>.json    # translated profiles (same structure)
  es/<region>/<gec>.json
```

Once pushed to GitHub, profiles are served from:

```
https://raw.githubusercontent.com/<USER>/coco-factbook/main/api/{lang}/{region}/{gec}.json
```

Notes on the format vs upstream factbook.json:

- `text` values are plain text (no `<p>`, `<br>`, `&eacute;` …).
- A `parsed` key may appear next to `text` — clients that render fields
  generically should skip it (or use it for charts/sorting).
- In non-English files, **field labels (JSON keys) are translated too**,
  except the structural keys `text` and `parsed`.

## Requirements

- Python 3.9+ (standard library only)
- git
- LibreTranslate running locally (only for the `translate` step):

```bash
# option A: pip (needs Python >= 3.10 for recent versions)
pip install libretranslate
libretranslate --load-only en,fr,es

# option B: docker
docker run -ti --rm -p 5000:5000 libretranslate/libretranslate --load-only en,fr,es
```

First start downloads the Argos translation models (~100 MB per language pair).

## Usage

```bash
python3 build.py fetch        # shallow-clone/update factbook.json source
python3 build.py transform    # clean + parse -> api/en (fast, ~seconds)
python3 build.py translate    # api/en -> api/fr + api/es via LibreTranslate
python3 build.py status       # progress / cache statistics

python3 build.py all          # everything in one go
```

Useful `translate` flags:

| flag | purpose |
|---|---|
| `--langs fr,es` | target languages (default `fr,es`) |
| `--countries europe/fr,europe/sp` | translate a subset (great for testing) |
| `--lt-url http://localhost:5000` | LibreTranslate endpoint |
| `--force` | re-write files that already exist in the target language |

### Translation time, caching, resuming

Translating the full dataset on CPU takes **several hours per language** —
that's normal for LibreTranslate. The pipeline is built for that:

- every translated string is cached in `cache/translations.sqlite`, so
  interrupting and re-running (`Ctrl-C`, then `python3 build.py translate`)
  resumes where it left off;
- already-written target files are skipped unless `--force` is passed;
- identical strings across countries (labels, recurring phrases) are
  translated once.

Test the setup on one small country first:

```bash
python3 build.py translate --countries europe/mn   # Monaco, ~1 min
```

## Deploying to GitHub

One-time setup (from this directory):

```bash
git init -b main
git add .
git commit -m "Initial multilingual factbook API"
# create an empty PUBLIC repo named coco-factbook on github.com, then:
git remote add origin https://github.com/<USER>/coco-factbook.git
git push -u origin main
```

That's it — `raw.githubusercontent.com` serves every file in the repo for
free, no GitHub Pages needed. Verify with:

```bash
curl https://raw.githubusercontent.com/<USER>/coco-factbook/main/api/fr/europe/fr.json
```

> Mind the size: the full 3-language dataset is roughly 150 MB of JSON.
> GitHub is fine with this (limit is 100 MB *per file*, ~1 GB per repo soft
> limit), but keep `source/` and `cache/` out of the repo (already in
> `.gitignore`).

### Refreshing the data

Upstream factbook.json refreshes weekly. To update:

```bash
python3 build.py all     # only new/changed strings hit LibreTranslate
git add api && git commit -m "Refresh factbook data" && git push
```

## Using it from the coco app

In `lib/modules/country/data/api/factbook_api.dart`, point `_baseUrl` at the
new repo and inject the locale:

```dart
static const _baseUrl =
    'https://raw.githubusercontent.com/<USER>/coco-factbook/main/api';

final uri = Uri.parse('$_baseUrl/$lang/$path.json'); // lang: en | fr | es
```

Two follow-up simplifications the new API enables:

- `_cleanFactbookText` in `factbook_repository_impl.dart` becomes a no-op
  (texts are pre-cleaned) — keep or remove.
- The repository's `_parseField` should skip the `parsed` key (one extra
  condition next to the existing `entry.key != 'text'` check) so parsed
  values don't render as child rows — or use them to display formatted
  numbers per locale.
