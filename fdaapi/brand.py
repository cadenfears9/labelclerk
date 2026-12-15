"""Single source of truth for the product name. Change brand.json (one value: "name") and rebuild:
   python3 site/build_site.py   (site + docs + accessibility statement)  then restart serve.py. API, MCP and OpenAPI titles read it at start-up."""
import json
from pathlib import Path
_B = json.loads((Path(__file__).resolve().parent.parent / "brand.json").read_text())
NAME = _B["name"]
SLUG = _B.get("slug") or NAME.lower().replace(" ", "-")
TAGLINE = _B["tagline"]
FEEDBACK_CONTACT = _B["feedback_contact"]
