# Label Clerk

[![cadenfears9/labelclerk MCP server](https://glama.ai/mcp/servers/cadenfears9/labelclerk/badges/score.svg)](https://glama.ai/mcp/servers/cadenfears9/labelclerk)

**Unofficial search, REST API and MCP server for the U.S. FDA's food ingredient and packaging inventories.**

Label Clerk copies FDA's public Human Foods Program inventories (GRAS notices, food contact notifications, substances added to food, color additives, 21 CFR indirect additives, SCOGS, TOR exemptions and more) into one searchable database. It then serves them three ways:

- a read-only **REST API** (`/v1`, OpenAPI 3.1 spec at `/openapi.json`),
- an **MCP server** for AI assistants (Streamable HTTP and stdio),
- a static, accessible **website** with one page per GRAS notice and CAS number.

Hosted: **https://labelclerk.com** · API docs: **https://labelclerk.com/docs** · MCP endpoint: **https://labelclerk.com/mcp**

A free tier is available; paid plans are coming. Without a key you can make a small number of trial calls per day per IP address.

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

### Remote (hosted, nothing to install)

**Claude Code**

```bash
claude mcp add --transport http label-clerk https://labelclerk.com/mcp
```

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

**Claude Desktop** (`claude_desktop_config.json`). This uses the `mcp-remote` bridge, which needs Node.js. You can also add the URL as a custom connector in Claude's settings.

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

### Local (stdio, your own copy of the data)

The stdio server reads `data/fda.db`, which you build yourself (see [Build the database](#build-the-database)). It is standard-library Python 3.9+, with no pip installs.

```bash
git clone https://github.com/cadenfears9/labelclerk.git
cd labelclerk
python3 run_pipeline.py all     # builds data/fda.db from FDA (about 25 minutes the first time)
claude mcp add label-clerk -- python3 -m fdaapi.mcp
```

For Cursor or Claude Desktop, use the same command in the config, with the absolute path to the clone as the working directory:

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

Endpoints: `/v1/substances`, `/v1/records/{dataset}/{record_id}`, `/v1/records/{dataset}/{record_id}/documents`, `/v1/gras/{grn}`, `/v1/gras/{grn}/letters`, `/v1/datasets`, `/v1/changes`, `/v1/export/{dataset}.csv` (planned paid tier). Full reference: https://labelclerk.com/docs and https://labelclerk.com/openapi.json.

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
- API docs: https://labelclerk.com/docs
- Terms of service: https://labelclerk.com/terms/
- Privacy policy: https://labelclerk.com/privacy/
- Accessibility statement: https://labelclerk.com/accessibility/
- Contact: hello@labelclerk.com

## License

Code: [MIT](LICENSE). FDA data: U.S. government public domain. Label Clerk is not affiliated with, endorsed by or sponsored by the U.S. Food and Drug Administration.
