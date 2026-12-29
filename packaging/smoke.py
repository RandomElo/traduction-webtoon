"""Vérifie l'exécutable construit : OCR embarqué, détection, rendu et serveur."""

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw

exe = str(Path(sys.argv[1]).resolve())
tmp = Path(tempfile.mkdtemp())
env = dict(os.environ, TRADUCTION_WEBTOON_HOME=str(tmp / "home"), TRADUCTION_WEBTOON_CACHE=str(tmp / "cache"))

page = Image.new("RGB", (900, 900), (150, 150, 150))
draw = ImageDraw.Draw(page)
draw.ellipse((150, 150, 750, 600), fill="white", outline="black", width=4)
for i, line in enumerate(["HELLO MY FRIEND", "HOW ARE YOU", "TODAY?"]):
    draw.text((280, 300 + i * 50), line, fill="black", font_size=36)
page.save(tmp / "page.png")

subprocess.run([exe, "--check"], check=True, env=env)
subprocess.run([exe, "--check-browser"], check=True, env=env)
subprocess.run(
    [exe, "translate", str(tmp / "page.png"), "-o", str(tmp / "out"),
     "--source-lang", "en", "--translator", "none"],
    check=True, env=env,
)
result = json.loads(next((tmp / "out").glob("*/page.json")).read_text("utf-8"))
text = " ".join(b["source_text"] for b in result["blocks"])
assert result["detector"] == "ctd" and "HELLO" in text.upper(), result

server = subprocess.Popen([exe, "--no-browser", "--port", "8799"], env=env)
try:
    for _ in range(60):
        time.sleep(1)
        try:
            token = json.loads((tmp / "home" / "config.json").read_text())["token"]
            request = urllib.request.Request(
                "http://127.0.0.1:8799/api/state", headers={"Cookie": f"traduction_webtoon_token={token}"}
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            assert b'"series"' in opener.open(request, timeout=5).read()
            break
        except OSError:
            continue
    else:
        raise SystemExit("le serveur ne répond pas")
finally:
    server.kill()
print("smoke ok")
