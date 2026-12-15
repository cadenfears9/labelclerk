#!/usr/bin/env python3
"""python3 serve.py [--host 127.0.0.1] [--port 8787]   (also reads HOST/PORT env vars for hosting)"""
import os, sys
from fdaapi.server import run
a = sys.argv[1:]
host = a[a.index("--host") + 1] if "--host" in a else os.environ.get("HOST", "127.0.0.1")
port = int(a[a.index("--port") + 1] if "--port" in a else os.environ.get("PORT", "8787"))
run(host, port)
