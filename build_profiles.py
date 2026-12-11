"""Resolve the official Bambu Lab X1 Carbon profiles shipped with OrcaSlicer into flat JSON files.

Usage: python3 build_profiles.py [ORCASLICER_VERSION]   (e.g. 2.5.3 or v2.5.3)
Env:   ORCA_PROFILE_DIR (default /opt/orcaslicer/profiles), ORCA_PROFILES_REF, ORCA_FILAMENT
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

REF = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1].strip() else os.environ.get("ORCA_PROFILES_REF", "v2.5.3")
REF = REF.strip()
if REF[0].isdigit():
    REF = "v" + REF
BASE = f"https://raw.githubusercontent.com/OrcaSlicer/OrcaSlicer/{REF}/resources/profiles/BBL"
ROOT = Path(os.environ.get("ORCA_PROFILE_DIR", "/opt/orcaslicer/profiles"))
SKIP = ("inherits", "from", "include", "setting_id", "renamed_from")

PROFILES = {
    "machine": ("machine", "Bambu Lab X1 Carbon 0.4 nozzle"),
    "process": ("process", "0.20mm Standard @BBL X1C"),
    "process-draft": ("process", "0.24mm Draft @BBL X1C"),
    "process-016": ("process", "0.16mm Optimal @BBL X1C"),
    "filament": ("filament", os.environ.get("ORCA_FILAMENT", "Bambu PETG Basic @BBL X1C")),
}


def fetch(folder, name):
    path = ROOT / folder / (name + ".json")
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    url = BASE + "/" + folder + "/" + urllib.parse.quote(name + ".json", safe="")
    request = urllib.request.Request(url, headers={"User-Agent": "OrcaSlicer-MCP/1.0"})
    with urllib.request.urlopen(request, timeout=40) as response:
        data = response.read()
    json.loads(data)
    path.write_bytes(data)
    return path


def merge(a, b):
    for key, value in b.items():
        if isinstance(value, dict) and isinstance(a.get(key), dict):
            merge(a[key], value)
        else:
            a[key] = value
    return a


def resolve(folder, name, seen=None):
    seen = seen or set()
    if name in seen:
        raise RuntimeError("inherit cycle: " + name)
    seen.add(name)
    child = json.loads(fetch(folder, name).read_text())
    result = resolve(folder, child["inherits"], seen) if child.get("inherits") else {}
    merge(result, {k: v for k, v in child.items() if k not in SKIP})
    for include in child.get("include", []):
        template = json.loads(fetch(folder, include).read_text())
        merge(result, {k: v for k, v in template.items() if k not in SKIP + ("type", "name", "instantiation")})
    result["type"] = child.get("type", result.get("type"))
    result["name"] = child.get("name", name)
    return result


if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    for out, (folder, name) in PROFILES.items():
        profile = resolve(folder, name)
        destination = ROOT / (out + ".json")
        destination.write_text(json.dumps(profile, indent=2, ensure_ascii=False) + "\n")
        print(f"{out}: {profile.get('name')} ({len(profile)} keys)")
