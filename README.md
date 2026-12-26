# Label Clerk

[![cadenfears9/labelclerk MCP server](https://glama.ai/mcp/servers/cadenfears9/labelclerk/badges/score.svg)](https://glama.ai/mcp/servers/cadenfears9/labelclerk)

**Unofficial search, REST API and MCP server for the U.S. FDA's food ingredient and packaging inventories.**

Label Clerk copies FDA's public Human Foods Program inventories (GRAS notices, food contact notifications, substances added to food, color additives, 21 CFR indirect additives, SCOGS, TOR exemptions and more) into one searchable database. It also covers a separate dataset of FDA New Dietary Ingredient (NDI) notifications, US state food-additive rules, and upcoming regulatory dates. It serves them three ways:

- a read-only **REST API** (`/v1`, OpenAPI 3.1 spec at `/openapi.json`),
- an **MCP server** for AI assistants (Streamable HTTP and stdio),
- a static, accessible **website** with one page per GRAS notice and CAS number.

The hosted copy covers 16,155 substance records, 5,553 linked documents and 742 parsed FDA GRAS response letters, plus 1,372 FDA NDI notifications, 53 state food-additive rule rows across CA, VA, WV, LA and TX, and 7 upcoming regulatory dates. Each record links back to its FDA or state .gov source.

- Website: **https://labelclerk.com**
- API docs: **https://labelclerk.com/docs/** (OpenAPI spec: https://labelclerk.com/openapi.json)
- MCP endpoint: **https://labelclerk.com/mcp** (Streamable HTTP)
- Pricing: **https://labelclerk.com/#pricing** (paid plans: https://labelclerk.com/billing/plans/)

## Pricing

One key works for both the REST API and the MCP server. Each API request or MCP tool call counts as one call. Plans are monthly.

| Plan | Price | Calls | Notes |
|---|---|---|---|
| No key | $0 | 30 a day per IP address | Trial calls |
| Free key | $0 | 1,000 a month (30 a minute) | For evaluation and personal projects. [Get a free key](https://labelclerk.com/#free-key) |
| Pro | $29 a month | 10,000 a month (120 a minute) | Commercial use, email support |
| Team | $79 a month | 50,000 a month (300 a minute) | Everything in Pro, plus CSV export of every inventory |

At the monthly limit the API returns HTTP 429; there are no overage charges. You can cancel a paid plan any time.

> **Not affiliated with FDA. Not legal or regulatory advice.** Label Clerk is an independent project. The data is copied from FDA's public inventories and may lag behind FDA or contain errors, including errors FDA published. Always confirm against the linked FDA source before you rely on a record for a label, a filing or a compliance decision. Use of FDA's name here is only to say where the data comes from, not to suggest endorsement.

## MCP server

Server name: `io.github.cadenfears9/labelclerk`. Tools (all read-only):

| Tool | What it does |
|---|---|
| `search_substances` | Search all 18 inventories by free text, name, CAS number, GRAS notice number, dataset, notifier, FDA status or date range |
| `get_record` | One record with every original FDA column, linked documents and, for GRAS notices, parsed letter fields |
| `get_gras_notice` | One GRAS notice by number, with FDA's response and, optionally, the extracted letter text |
| `list_datasets` | The 18 inventories, record counts, FDA's "last updated" date and when this copy was fetched |
| `recent_changes` | Records added, changed or removed between data refreshes, plus the latest GRAS decisions |
| `search_ndi_notifications` | Search FDA's public list of New Dietary Ingredient notifications (dietary supplements; kept separate from the food inventories) |
| `get_ndi_notification` | One NDI notification by number, with FDA's regulations.gov link and FDA's content-current-as-of date |
| `list_state_laws` | Enacted US state food-additive statutes and effective dates, linked by CAS number to FDA substance records, with a status-as-of date and primary .gov source links |
| `upcoming_catalysts` | Upcoming and recent federal FDA and US state food-additive dates, with a status-as-of date and official .gov citations |

### Remote (hosted, nothing to install)

**Cursor** (`~/.cursor/mcp.json` or `.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "label-clerk": {
      "url": "https://labelclerk.com/mcp"
    }
  }
}
```

**Desktop clients that only launch local servers.** Use the `mcp-remote` bridge, which needs Node.js. Some desktop clients can also add the URL directly as a remote connector.

```json
{
  "mcpServers": {
    "label-clerk": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://labelclerk.com/mcp"]
    }
  }
}
```

To send an API key, add the header `Authorization: Bearer YOUR_KEY` (or `X-API-Key`) in clients that support custom headers.

### Copy-paste Streamable HTTP recipes

Standard MCP client config:

```json
{
  "mcpServers": {
    "label-clerk": {
      "url": "https://labelclerk.com/mcp"
    }
  }
}
```

With a free key (optional; raises the limit to 1,000 calls a month):

```json
{
  "mcpServers": {
    "label-clerk": {
      "url": "https://labelclerk.com/mcp",
      "headers": { "Authorization": "Bearer YOUR_KEY" }
    }
  }
}
```

List California state food-additive rules that mention Red No. 3:

```bash
curl -sS -X POST https://labelclerk.com/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_state_laws","arguments":{"state":"CA","query":"Red No. 3"}}}'
```

Search FDA NDI notifications:

```bash
curl -sS -X POST https://labelclerk.com/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search_ndi_notifications","arguments":{"query":"nicotinamide mononucleotide","limit":3}}}'
```

No session setup is needed for these calls. To start a session first, send `initialize`:

```bash
curl -sS -X POST https://labelclerk.com/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"my-client","version":"1.0"}}}'
```

### Local (stdio, your own copy of the data)

The stdio server reads `data/fda.db`, which you build yourself (see [Build the database](#build-the-database)). It is standard-library Python 3.9+, with no pip installs.

```bash
git clone https://github.com/cadenfears9/labelclerk.git
cd labelclerk
python3 run_pipeline.py all     # builds data/fda.db from FDA (about 25 minutes the first time)
python3 -m fdaapi.mcp           # stdio server; your MCP client runs this command
```

In clients that take a JSON config, such as Cursor, point the server at that command, with the absolute path to the clone as the working directory:

```json
{
  "mcpServers": {
    "label-clerk-local": {
      "command": "python3",
      "args": ["-m", "fdaapi.mcp"],
      "cwd": "/absolute/path/to/labelclerk"
    }
  }
}
```

(If your client has no `cwd` option, use `"command": "sh", "args": ["-c", "cd /absolute/path/to/labelclerk && exec python3 -m fdaapi.mcp"]`.)

## REST API

Base URL `https://labelclerk.com`. Read-only. Every response carries a `meta` block with the disclaimer, the FDA source and the build time.

```bash
# search by CAS number
curl 'https://labelclerk.com/v1/substances?cas=57-50-1&limit=3'

# free text, one inventory
curl 'https://labelclerk.com/v1/substances?q=lactase&dataset=GRASNotices&limit=5'

# one GRAS notice, with parsed FDA letter fields
curl https://labelclerk.com/v1/gras/1232

# the inventories and when each was last updated at FDA
curl https://labelclerk.com/v1/datasets

# recent changes between refreshes
curl https://labelclerk.com/v1/changes

# with an API key
curl -H 'Authorization: Bearer YOUR_KEY' 'https://labelclerk.com/v1/substances?q=sucrose'
```

Endpoints: `/v1/substances`, `/v1/records/{dataset}/{record_id}`, `/v1/records/{dataset}/{record_id}/documents`, `/v1/gras/{grn}`, `/v1/gras/{grn}/letters`, `/v1/datasets`, `/v1/changes`, `/v1/ndi`, `/v1/ndi/{ndin}`, `/v1/state-laws`, `/v1/catalysts`, `/v1/export/{dataset}.csv` (Team plan). Full reference: https://labelclerk.com/docs and https://labelclerk.com/openapi.json.

## Data sources

All data comes from FDA's Human Foods Program inventory portal, https://www.hfpappexternal.fda.gov/scripts/fdcc/, and from the response letters it links to on fda.gov. The 18 inventories:

AnimalCellCultureFoods, CEDI, ColorAdditives, ENV-FCN, FAP-CAP, FCN, FCN-no-longer-effective, FinalRules, FoodSubstances (formerly EAFUS), GRASNotices, GenomeEditedPlants, IndirectAdditives, NewPlantVarietyConsultations, NewProteinConsultations, Postmarket, RecycledPlastics, SCOGS, TOR.

Each record links back to its FDA page. Letters are linked and, for recent GRAS notices, parsed; older letters that FDA only hosts in a web archive are link-only. Parsing is heuristic: check the original letter. Known gaps (missing filing dates, CAS numbers read out of free text, link-only archive letters) are written to a data-quality report when you run the pipeline.

**License of the data.** Content published by FDA is a work of the U.S. government and is in the public domain. Label Clerk makes no claim over it. The MIT license below covers this repository's code only.

## Build the database

```bash
python3 run_pipeline.py status          # has FDA changed anything since the last build? (18 requests)
python3 run_pipeline.py all             # fetch -> build data/fda.db -> data-quality checks
python3 run_pipeline.py fetch           # only download     (--use-cache: no network; --only GRASNotices FCN; --no-details)
python3 run_pipeline.py build           # raw files -> data/fda.db (atomic)
python3 run_pipeline.py check           # data-quality report (20 live spot-check requests)
python3 run_pipeline.py letters-fetch   # optional: download FDA response letters (needs patience, see below)
python3 run_pipeline.py letters-extract # parse downloaded letters into the 'letters' table (needs pdftotext from poppler-utils)
```

The pipeline sends one read-only GET request at a time with a pause between requests. `letters-fetch` honors the `Crawl-Delay: 30` in fda.gov's robots.txt, so it takes hours; it is resumable. It never visits the Archive-It links.

Run the server locally with `python3 serve.py` (http://127.0.0.1:8787: API, `/docs`, `/openapi.json`, `/mcp`). Run the tests with `python3 -m unittest discover -s tests`. The static site generator is not part of this repository; the server serves a built site from `site/public` if you provide one.

### Layout

```
run_pipeline.py     CLI for the pipeline
serve.py            HTTP server: REST API, OpenAPI, /mcp
fdaetl/             fetch, parse, load and build the SQLite database; letters fetch and extract
fdaapi/             store (queries), server (HTTP), mcp (JSON-RPC tools, stdio + Streamable HTTP), keys, billing (off by default)
tests/              unit and integration tests; mcp_client_check.py uses the official MCP Python SDK
Dockerfile          container for hosting (expects data/fda.db to exist)
fly.toml.example    example Fly.io config
```

## Links

- Website: https://labelclerk.com
- API docs: https://labelclerk.com/docs/
- MCP endpoint: https://labelclerk.com/mcp
- Pricing: https://labelclerk.com/#pricing
- Plans: https://labelclerk.com/billing/plans/
- Terms of service: https://labelclerk.com/terms/
- Privacy policy: https://labelclerk.com/privacy/
- Accessibility statement: https://labelclerk.com/accessibility/
- Contact: hello@labelclerk.com

## License

Code: [MIT](LICENSE). FDA data: U.S. government public domain. Label Clerk is not affiliated with, endorsed by or sponsored by the U.S. Food and Drug Administration.
