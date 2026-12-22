# FDA Food Ingredient & Packaging Inventories: Day 1 ETL

A rerunnable pipeline that downloads all 18 FDA inventories from
https://www.hfpappexternal.fda.gov/scripts/fdcc/ and loads them into one SQLite database,
`data/fda.db`. Day 2+ will add letter-text extraction, a read-only API and an MCP server on top of it.

Status: local only. Nothing is published or deployed. The pipeline sends read-only GET requests to
hfpappexternal.fda.gov, one at a time with a 0.6 s pause. It never touches www.fda.gov, so the
robots.txt `Crawl-Delay: 30` there is not in play. No letter PDFs are downloaded and the Archive-It links are not visited.

## Rerun

```
cd /workspace/fda-api
python3 run_pipeline.py all          # fetch -> build -> data-quality checks (about 2 min when raw files are current, about 25 min from scratch)
python3 run_pipeline.py status       # 18 requests: has FDA changed anything since the last build?
python3 run_pipeline.py refresh      # status-driven refresh: only runs fetch/build/letters/snapshot if FDA changed (pass --force to run anyway)
python3 run_pipeline.py fetch        # only download   (--use-cache: no network; --only GRASNotices FCN; --no-details)
python3 run_pipeline.py build        # raw files -> data/fda.db (atomic: builds fda.db.tmp then renames)
python3 run_pipeline.py check        # reports/data_quality_report.md + .json (makes 20 live spot-check requests)
```

Python 3.9+, standard library only (no pip installs).

## Layout

```
run_pipeline.py          CLI
fdaetl/config.py         the 18 inventories, URLs, request delay
fdaetl/fetch.py          polite sequential fetcher, GRAS detail pages, manifest, 'status' probe
fdaetl/csvparse.py       CSV cleaner (cp1252, note rows, =T("x"), entities, tags, quote doubling)
fdaetl/htmlparse.py      stdlib HTML table parser for listing and detail pages
fdaetl/load.py           raw -> per-inventory rows, record ids, document links
fdaetl/build.py          writes SQLite: per-inventory tables, substances, documents, datasets, change_log, change_events
fdaetl/ledger.py         append-only change_events + refresh_runs ledger, field/letter diffs, 20% sanity guard, DB snapshots
fdaetl/checks.py         data-quality report and live spot checks
data/raw/                listing/ (18 showAll pages), csv/ (14 exports), detail/GRASNotices/ (1,375 pages), manifest.json
data/fda.db              the database
reports/                 data_quality_report.md / .json
```

## What the pipeline does

1. **Fetch.** For each of the 18 sets it gets the `showAll=true` listing page (FDA's own record count and links) and tries the CSV
   export (`XMLService.cfm?method=downloadxls&set=<SET>`). The export is only used if it really is CSV. For 4 sets the export
   is an HTML style dump, so they are loaded from the listing table instead: `FinalRules`, `FAP-CAP`, `FCN-no-longer-effective`, `AnimalCellCultureFoods`.
   Then it fetches one detail page per GRAS notice (1,375). The pages are validated, because the server sometimes answers 200
   with the portal home page.
2. **Clean.** The exports are Windows-1252 CSV with note rows above the header. Values are wrapped as `=T("1")`, and contain
   HTML entities, `<br>`, `<sub>`, `<sup>` tags and doubled quotes. The note rows go into `datasets.notes`; `<br>` and the "♦" alt-name
   separator become ` | `; sub/superscripts become Unicode where possible; whitespace is squashed; empty strings become NULL.
3. **Join documents.** The CSVs have no links. Letter, notice and decision links come from the listing pages (GRAS letters, ENV-FCN decisions,
   NPC letters, SCOGS) and from the GRAS detail pages (notice parts, additional correspondence). They are joined by record id.
   The 6 inventories whose CSV has no id (`FoodSubstances`, `IndirectAdditives`, `CEDI`, `ColorAdditives`, `Postmarket`, `NewPlantVarietyConsultations`)
   are joined to their listing row on CAS + name (+ designation); all 9,474 such rows matched one-to-one.
4. **Load** into SQLite, then run the data-quality checks.

## Schema (`data/fda.db`)

- **One table per inventory** (18, names in the table below). Every original CSV/HTML column is kept as TEXT under a snake_case
  name (e.g. `gras_notices.date_of_closure`). Cleaned text only: dates keep FDA's original format there. Added columns:
  `record_id`, `html_id`, `source_url`, `fetched_at`, `row_hash`.
- **`substances`**: unified table, 16,155 rows, primary key (`dataset`, `record_id`).
  `dataset`, `record_id`, `substance_name`, `cas_number`, `cas_source` (`column` or `extracted_from_text`), `notifier`, `other_names`,
  `date_received`, `date_decision` (ISO; `YYYY` only for SCOGS), `status` (FDA response/status), `intended_use` (use or technical effect),
  `source_url` (FDA record page, or the inventory page when it has none), `letter_url`, `letter_source_type`, `notice_url`,
  `inventory_last_updated`, `fetched_at`, `row_hash`. Mapping per inventory is in `fdaetl/build.py` (`u_*` functions).
- **`documents`**: every document link found, 5,553 rows: `dataset, record_id, doc_type, label, url, source_type, found_in` (listing or detail),
  `fetched_at, url_raw`. `source_type`: `fda_pdf`, `fda_html`, `archive_it`, `regulations_gov`, `ntis`.
- **`datasets`**: one row per inventory: title, URLs, format, FDA last-updated date, FDA's record count, rows loaded, fetch time, note rows.
- **`change_log`**: legacy added/changed/removed summary between builds. `build_info`: build time and fill-in counters.
- **`change_events`** and **`refresh_runs`**: append-only field-level change ledger for substances and parsed GRAS response letters (tracks `entity_type`, `entity_id`, `dataset`, `cas`, `grn`, `change`, `field`, `old_val`, `new_val`, `detected_at`, `source_url`, `as_of_date`), exposed via `GET /v1/changes?detail=fields`, MCP `recent_changes`, and the public `/changes/` page.

Example: `SELECT dataset, record_id, substance_name, letter_url FROM substances WHERE cas_number='57-50-1';`

## Sources and dates (this build, fetched 2026-12-13)

| inventory (set) | table | rows | source | FDA 'last updated' | fetched (UTC) |
|---|---|---|---|---|---|
| Human Food Made with Cultured Animal Cells Inventory (`AnimalCellCultureFoods`) | `animal_cell_culture_foods` | 5 | HTML table (showAll): https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=AnimalCellCultureFoods | 02/19/2026 | 2026-12-13T19:02:06Z |
| Cumulative Estimated Daily Intake (CEDI) (`CEDI`) | `cedi` | 1308 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=CEDI | 2/9/2026 | 2026-12-13T19:01:36Z |
| Regulatory Status of Color Additives (`ColorAdditives`) | `color_additives` | 304 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=ColorAdditives | 8/14/2026 | 2026-12-13T19:01:41Z |
| Inventory of Environmental Impact Decisions for Food Contact Substance Notifications (`ENV-FCN`) | `env_fcn` | 1803 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=ENV-FCN | 9/30/2026 | 2026-12-13T19:01:12Z |
| Food Additive and Color Additive Petitions Under Review or Held in Abeyance (`FAP-CAP`) | `fap_cap` | 31 | HTML table (showAll): https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=FAP-CAP | 11/09/2026 | 2026-12-13T19:01:57Z |
| Inventory of Effective Food Contact Substance (FCS) Notifications (`FCN`) | `fcn` | 1768 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=FCN | 9/30/2026 | 2026-12-13T19:01:05Z |
| Food Contact Substance (FCS) Notifications that are No Longer Effective (`FCN-no-longer-effective`) | `fcn_no_longer_effective` | 35 | HTML table (showAll): https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=FCN-no-longer-effective | 01/06/2025 | 2026-12-13T19:01:06Z |
| Final Rules and Final Orders: Food Additives and Color Additives (`FinalRules`) | `final_rules` | 630 | HTML table (showAll): https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=FinalRules | 12/10/2026 | 2026-12-13T19:01:55Z |
| Substances Added to Food (formerly EAFUS) (`FoodSubstances`) | `food_substances` | 3970 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=FoodSubstances | 9/8/2026 | 2026-12-13T19:01:22Z |
| GRAS Notices (`GRASNotices`) | `gras_notices` | 1375 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=GRASNotices | 12/4/2026 | 2026-12-13T19:00:58Z |
| Premarket Meetings Regarding Food from Genome Edited Plants (`GenomeEditedPlants`) | `genome_edited_plants` | 13 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=GenomeEditedPlants | 11/17/2026 | 2026-12-13T19:02:05Z |
| Inventory of Food Contact Substances Listed in 21 CFR (`IndirectAdditives`) | `indirect_additives` | 3646 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=IndirectAdditives | 5/4/2026 | 2026-12-13T19:01:32Z |
| New Plant Variety Consultations (`NewPlantVarietyConsultations`) | `new_plant_variety_consultations` | 226 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=NewPlantVarietyConsultations | 11/18/2026 | 2026-12-13T19:02:03Z |
| New Protein Consultations (`NewProteinConsultations`) | `new_protein_consultations` | 20 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=NewProteinConsultations | 6/9/2025 | 2026-12-13T19:02:00Z |
| Post-market Determinations that the Use of a Substance is not GRAS (`Postmarket`) | `postmarket` | 20 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=Postmarket | 5/8/2025 | 2026-12-13T19:01:52Z |
| Submissions on Post-Consumer Recycled (PCR) Plastics for Food-Contact Articles (`RecycledPlastics`) | `recycled_plastics` | 476 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=RecycledPlastics | 12/4/2026 | 2026-12-13T19:01:49Z |
| SCOGS (Select Committee on GRAS Substances) (`SCOGS`) | `scogs` | 381 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=SCOGS | 2/13/2025 | 2026-12-13T19:01:43Z |
| Threshold of Regulation (TOR) Exemptions (`TOR`) | `tor` | 144 | CSV export: https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=TOR | 7/30/2026 | 2026-12-13T19:01:46Z |

Record pages are `https://www.hfpappexternal.fda.gov/scripts/fdcc/?set=<SET>&id=<id>`. Raw files and the build time are kept in `data/raw/manifest.json`.
FDA's website content is public domain (US government work), but FDA's name and logo may not be used to suggest endorsement. Link to letters and notices, do not re-host them.

## Known gaps

- **Letters are links only.** No letter or notice file has been downloaded (Day 2). 582 GRAS letters (GRN 1–582), 1,122 ENV-FCN documents, 34 NPC and 381 SCOGS links
  are on Archive-It, which has a bot check; the links are recorded and not visited.
- 51 GRAS notices are pending (no letter yet; GRN 1369 also has no notice link yet). **FCN has no letters or notices on HFP pages**, only environmental-decision documents (dataset ENV-FCN, joinable on FCN number).
- **GRAS filing date is blank for 697 of 1,375 notices** in both the CSV and the detail pages (FDA does not publish it). `date_received` is NULL for those.
- **CAS numbers.** GRAS, FinalRules, FAP-CAP and the consultation inventories have no CAS column. For FCN, ENV-FCN, FCN-no-longer-effective and TOR the CAS is read out of the substance text with a regex
  (3,094 rows, `cas_source='extracted_from_text'`), so it is missing when the text does not state one. 6 CAS numbers fail the check-digit test as published by FDA; the 977xxx-xx-x values are FDA's own IDs, not CAS numbers.
- 132 replaced FCNs have a name only in ENV-FCN; the pipeline copies it into `substances`. Their notifier, use and date are blank at FDA.
- The GRAS CSV drops superscripts (10<sup>9</sup> CFU becomes "109"). For 18 notices `substances.intended_use` therefore uses the detail-page text; the per-inventory table keeps the CSV text.
- Names are free text, not normalized: no synonym merging or de-duplication across inventories yet. Synonym columns (`syn01..`) live only in the per-inventory tables; `substances.other_names` is filled for FoodSubstances, ColorAdditives, SCOGS and Postmarket.
- 21 CFR citations stay as text columns; they are not split into a separate table.
- Detail pages are fetched for GRAS only. Other inventories' detail pages add little beyond the CSV/listing and were not scraped.
- Upstream typos kept as published: GRN 953 basis "Scientific procedurews", GRN 979 basis "AB Enzymes Inc.", "&ades;" in ColorAdditives GrapeSkinExtract, SCOGS CAS value "68915-31-1-2" and "There is no ID Code", and a few malformed
  fda.gov URLs (stray space or `//`) which are fixed in `documents.url` with the original in `url_raw`.
- Full details and counts: `reports/data_quality_report.md`.

## Monthly refresh plan

Run `python3 run_pipeline.py status` (18 listing requests) and compare each inventory's "Page Last Updated" date and "Records Found" with the last build; then run `python3 run_pipeline.py all`, which refetches only changed
GRAS detail pages (by per-row hash) and writes every added, changed or removed record to `change_log` by comparing `row_hash` with the previous database.

## Day 2-4 (added 2026-12-13): letters, API, MCP, site

Still local only. See LAUNCH.md for going live (needs Caden's approval).

~~~
python3 run_pipeline.py letters-fetch     # polite download of FDA response letters (robots.txt Crawl-delay 30 s, one at a time, cached, resumable)
python3 run_pipeline.py letters-extract   # rerunnable: pdftotext + field parsing -> 'letters' table (also runs after 'build')
python3 site/build_site.py                # static site -> site/public (SITE_URL=https://... for canonical/sitemap)
python3 serve.py                          # http://127.0.0.1:8787  site + /v1 API + /docs + /openapi.json + /mcp
python3 -m fdaapi.mcp                     # MCP over stdio
python3 -m fdaapi.keys create --tier free|pro|bulk [--email a@b.co]   # API keys (sha256 hashes in data/keys.db); 'bulk' = Team. Free keys are also self-serve at /#free-key (POST /api/keys/free)
python3 run_pipeline.py webhooks          # dispatch pending change_events to active Pro/Team webhooks (also runs after 'refresh')
python3 -m unittest discover -s tests -p 'test_*.py' # all tests (API, MCP, keys, signup, billing)
.venv-test/bin/python tests/mcp_client_check.py      # official MCP Python SDK client (pip mcp 2.3.0), HTTP + stdio
~~~

- fdaetl/letters_fetch.py, letters_extract.py: cache in data/raw/letters/ (index.jsonl), log in logs/letters_fetch.log, pid in logs/letters_fetch.pid. Archive-It (GRN 1-582) is never visited.
  letters columns: grn, source_url, letter_date (+source), fda_response (parsed: no questions / ceased to evaluate / insufficient basis / withdrawn), listing_status (FDA label), subject, intended_use, conditions (JSON list), is_correction, pages, chars, needs_ocr, text.
  Parsing is heuristic; PDF text loses superscripts (10^10 reads '1010'). tesseract is not installed, so scanned PDFs are flagged needs_ocr=1, not OCR'd.
- fdaapi/: store.py (queries), server.py (HTTP), mcp.py (JSON-RPC tools), keys.py (tiers, approved 2026-12-14: anon 30/day per IP and 10/min; free 1,000/mo and 30/min; pro 10,000/mo and 120/min + up to 5 webhooks; bulk = Team 50,000/mo and 300/min + up to 20 webhooks + CSV export; free-key signup: one active key per email, 3 keys per IP per day), webhooks.py (paid-tier HTTPS FDA change webhooks stored in keys.db with SSRF guard, HMAC-SHA256 signing via X-LabelClerk-Signature, /v1/webhooks CRUD + /test ping, and auto-disable after 5 failures), billing.py (Stripe, off unless BILLING_ENABLED=1; see PRICING.md). Unknown API or MCP arguments are rejected, never ignored. KEYS_DB / WAITLIST_DB env vars move state to a volume.
- site/build_site.py: landing, 1,375 GRN pages, 6,784 CAS pages, GRAS index, dataset page, sitemap, robots, 404. Product name lives in brand.json (one value, 'name'); change it and rerun build_site.py + restart serve.py. Current name: Label Clerk. Accessibility target WCAG 2.2 AA; see site /accessibility/.
