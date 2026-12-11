"""OrcaSlicer MCP: on-demand STL inspection and Bambu Lab slicing over Streamable HTTP.

Reads STL files from a Nextcloud (WebDAV) folder, slices them headlessly with the
official OrcaSlicer AppImage and uploads a verified .gcode.3mf back to Nextcloud.
It never watches folders, controls a printer or submits a print.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path, PurePosixPath

from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

ORCA_HOME = Path(os.environ.get("ORCA_HOME", "/opt/orcaslicer"))
VERSION_FILE = ORCA_HOME / "version"
APP_VERSION = VERSION_FILE.read_text().strip() if VERSION_FILE.exists() else "unknown"
PROFILE_DIR = Path(os.environ.get("ORCA_PROFILE_DIR", str(ORCA_HOME / "profiles")))
ORCA = os.environ.get("ORCA_BIN", str(ORCA_HOME / "rootfs" / "AppRun"))
STATE_DIR = Path(os.environ.get("ORCA_STATE_DIR", "/var/lib/orcaslicer"))
WORK = STATE_DIR / "jobs"
DATA_DIR = os.environ.get("ORCA_DATA_DIR", "/opt/orcaslicer_data")
MAX_STL_BYTES = int(os.environ.get("MAX_STL_MB", "100")) * 1024 * 1024
BED_TYPE = os.environ.get("ORCA_BED_TYPE", "Textured PEI Plate")

mcp = FastMCP(
    "OrcaSlicer MCP",
    instructions=(
        "Prepare Bambu Lab X1 Carbon STL files on demand. Inspect geometry, "
        "orient and slice with OrcaSlicer, then upload a verified .gcode.3mf to "
        "Nextcloud. No folder watcher, printer control or print submission."
    ),
    host=os.environ.get("MCP_HOST", "0.0.0.0"),
    port=int(os.environ.get("MCP_PORT", "8765")),
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
)


def config():
    values = {
        "user": os.environ.get("NC_USER", ""),
        "password": os.environ.get("NC_PASS", ""),
        "url": os.environ.get("NC_URL", "").rstrip("/"),
        "input": os.environ.get("NC_INPUT_DIR", "STL").strip("/"),
        "output": os.environ.get("NC_OUTPUT_DIR", "3MF_READY").strip("/"),
    }
    if not values["user"] or not values["password"] or not values["url"]:
        raise RuntimeError(
            "Nextcloud is not configured. Set NC_URL, NC_USER and NC_PASS in the "
            "service environment file, then restart orcaslicer-mcp."
        )
    if not values["url"].startswith(("https://", "http://")):
        raise ValueError("NC_URL must be an HTTP(S) WebDAV URL.")
    return values


def safe_relative(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("A relative STL path is required.")
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("The path must stay inside the configured Nextcloud STL folder.")
    if path.suffix.lower() != ".stl":
        raise ValueError("Only STL input files are accepted.")
    return str(path)


def webdav(method: str, relative: str, body: bytes | None = None, depth: str | None = None):
    cfg = config()
    encoded = "/".join(urllib.parse.quote(part, safe="") for part in relative.strip("/").split("/") if part)
    url = cfg["url"] + ("/" + encoded if encoded else "/")
    token = base64.b64encode(f'{cfg["user"]}:{cfg["password"]}'.encode()).decode()
    headers = {"Authorization": "Basic " + token, "User-Agent": "OrcaSlicer-MCP"}
    if depth:
        headers["Depth"] = depth
    if method == "PROPFIND":
        headers["Content-Type"] = "application/xml; charset=utf-8"
    if method == "PUT":
        headers["Content-Type"] = "application/octet-stream"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read(2048).decode("utf-8", "replace")
        raise RuntimeError(f"Nextcloud WebDAV returned HTTP {exc.code}: {detail[:400]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Nextcloud WebDAV connection failed: {exc.reason}") from exc


def list_folder(relative: str):
    request_body = b"""<?xml version="1.0" encoding="UTF-8"?>
    <d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:getcontentlength/><d:getlastmodified/></d:prop></d:propfind>"""
    status, payload = webdav("PROPFIND", relative, request_body, "1")
    if status != 207:
        raise RuntimeError(f"Unexpected WebDAV response: HTTP {status}")
    root = ET.fromstring(payload)
    ns = {"d": "DAV:"}
    result = []
    for index, response in enumerate(root.findall("d:response", ns)):
        if index == 0:
            continue  # PROPFIND Depth:1 returns the requested folder itself first
        prop = response.find(".//d:prop", ns)
        if prop is None:
            continue
        resource_type = prop.find("d:resourcetype", ns)
        is_dir = resource_type is not None and resource_type.find("d:collection", ns) is not None
        href = response.findtext("d:href", default="", namespaces=ns)
        name = urllib.parse.unquote(href.rstrip("/").rsplit("/", 1)[-1])
        if name:
            result.append({
                "name": name,
                "type": "directory" if is_dir else "file",
                "size_bytes": int(prop.findtext("d:getcontentlength", default="0", namespaces=ns) or 0),
                "modified": prop.findtext("d:getlastmodified", default="", namespaces=ns),
            })
    return result


def download_stl(relative_path: str):
    cfg = config()
    relative = safe_relative(relative_path)
    _, payload = webdav("GET", cfg["input"] + "/" + relative)
    if not payload or len(payload) > MAX_STL_BYTES:
        raise ValueError(f"STL is empty or exceeds the {MAX_STL_BYTES // (1024 * 1024)} MiB limit.")
    job = WORK / uuid.uuid4().hex
    job.mkdir(mode=0o700, parents=True, exist_ok=False)
    local = job / Path(relative).name
    local.write_bytes(payload)
    return local


def run_orca(arguments: list[str], timeout: int = 900):
    command = [
        "/usr/bin/xvfb-run", "-a", ORCA,
        "--datadir", DATA_DIR,
        "--logfile", str(STATE_DIR / "orca-cli.log"),
    ] + arguments
    result = subprocess.run(
        command, cwd=str(STATE_DIR), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        timeout=timeout, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"OrcaSlicer failed (exit {result.returncode}): {result.stdout[-2500:]}")
    return result.stdout[-6000:]


def slice_report(path: Path):
    report = {
        "file": path.name,
        "size_bytes": path.stat().st_size,
        "orcaslicer_version": APP_VERSION,
        "contains_gcode": False,
    }
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        gcode = [name for name in names if name.lower().endswith(".gcode")]
        if not gcode:
            raise RuntimeError("The exported 3MF does not contain G-code; refusing upload.")
        report["contains_gcode"] = True
        report["gcode_entry"] = gcode[0]
        if "Metadata/slice_info.config" in names:
            metadata = archive.read("Metadata/slice_info.config").decode("utf-8", "replace")
            for key, output in (
                ("prediction", "estimated_time_seconds"),
                ("weight", "filament_weight_g"),
                ("support_used", "supports_used"),
            ):
                match = re.search(r'<metadata key="' + re.escape(key) + r'" value="([^"]*)"', metadata)
                if match:
                    report[output] = match.group(1)
            report["warnings"] = re.findall(r'<warning msg="([^"]+)"[^>]*/>', metadata)
    return report


@mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
async def health(request: Request):
    return JSONResponse({
        "status": "ok",
        "service": "OrcaSlicer MCP",
        "orcaslicer_version": APP_VERSION,
        "nextcloud_configured": bool(os.environ.get("NC_URL") and os.environ.get("NC_USER") and os.environ.get("NC_PASS")),
        "input_mode": "on-demand",
        "printer_control": False,
    })


@mcp.tool()
def list_stl_files() -> dict:
    """List STL files and subfolders in the configured Nextcloud input folder."""
    cfg = config()
    entries = [e for e in list_folder(cfg["input"]) if e["type"] == "directory" or e["name"].lower().endswith(".stl")]
    return {"folder": cfg["input"], "files": entries}


@mcp.tool()
def inspect_stl(relative_path: str) -> dict:
    """Download a Nextcloud STL temporarily and inspect dimensions, triangles and faces."""
    local = download_stl(relative_path)
    try:
        output = run_orca(["--inspect-mesh", str(local)], timeout=180)
        start = output.find("{")
        if start < 0:
            raise RuntimeError(f"OrcaSlicer did not return geometry JSON: {output[-2000:]}")
        return {"source": relative_path, "geometry": json.loads(output[start:])}
    finally:
        shutil.rmtree(local.parent, ignore_errors=True)


@mcp.tool()
def slice_stl(
    relative_path: str,
    quality: str = "standard",
    strength: str = "standard",
    supports: str = "auto",
    support_on_build_plate_only: bool = True,
    orientation: str = "auto",
) -> dict:
    """Slice an STL for a Bambu Lab X1 Carbon and upload a verified .gcode.3mf to Nextcloud.

    quality: draft|standard|fine; strength: light|standard|strong; supports: auto|on|off;
    orientation: auto|keep. Nothing is sent to the printer.
    """
    cfg = config()
    if quality not in {"draft", "standard", "fine"}:
        raise ValueError("quality must be draft, standard or fine.")
    if strength not in {"light", "standard", "strong"}:
        raise ValueError("strength must be light, standard or strong.")
    if supports not in {"auto", "on", "off"}:
        raise ValueError("supports must be auto, on or off.")
    if orientation not in {"auto", "keep"}:
        raise ValueError("orientation must be auto or keep.")

    local = download_stl(relative_path)
    try:
        process_name = {"draft": "process-draft.json", "standard": "process.json", "fine": "process-016.json"}[quality]
        process_settings = json.loads((PROFILE_DIR / process_name).read_text())
        if strength == "light":
            process_settings.update({"wall_loops": "2", "sparse_infill_density": "10%"})
        elif strength == "standard":
            process_settings.update({"wall_loops": "3", "sparse_infill_density": "20%", "sparse_infill_pattern": "gyroid"})
        else:
            process_settings.update({"wall_loops": "4", "sparse_infill_density": "35%", "sparse_infill_pattern": "gyroid"})
        if supports == "on":
            process_settings["enable_support"] = "1"
        elif supports == "off":
            process_settings["enable_support"] = "0"
        process_settings["support_on_build_plate_only"] = "1" if support_on_build_plate_only else "0"
        override_process = local.parent / "process-overrides.json"
        override_process.write_text(json.dumps(process_settings, ensure_ascii=False, indent=2) + "\n")
        arguments = [
            "--curr-bed-type", BED_TYPE,
            "--load-settings", str(PROFILE_DIR / "machine.json") + ";" + str(override_process),
            "--load-filaments", str(PROFILE_DIR / "filament.json"),
        ]
        if orientation == "auto":
            arguments += ["--orient", "1"]
        arguments += ["--arrange", "1"]
        output = local.parent / (local.stem + ".gcode.3mf")
        log_tail = run_orca(
            arguments + ["--slice", "0", "--strict", "--export-3mf", str(output), str(local)],
            timeout=1800,
        )
        report = slice_report(output)
        output_name = f"{local.stem}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.gcode.3mf"
        status, _ = webdav("PUT", cfg["output"] + "/" + output_name, output.read_bytes())
        if status not in (200, 201, 204):
            raise RuntimeError(f"Nextcloud upload failed: HTTP {status}")
        report.update({
            "source": relative_path,
            "output_path": cfg["output"] + "/" + output_name,
            "machine_profile": "Bambu Lab X1 Carbon 0.4 nozzle",
            "filament_profile": "Bambu PETG Basic @BBL X1C",
            "build_plate": BED_TYPE,
            "quality": quality,
            "strength": strength,
            "supports": supports,
            "orientation": orientation,
            "cli_log_tail": log_tail[-600:],
            "printed": False,
        })
        return report
    finally:
        shutil.rmtree(local.parent, ignore_errors=True)


if __name__ == "__main__":
    WORK.mkdir(parents=True, exist_ok=True)
    mcp.run(transport="streamable-http")
