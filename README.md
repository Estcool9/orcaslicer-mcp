# OrcaSlicer MCP

A small [Model Context Protocol](https://modelcontextprotocol.io) server that lets an AI assistant prepare 3D prints **on demand** with the official, headless [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer) AppImage.

- Reads STL files from a Nextcloud folder (WebDAV)
- Inspects geometry, orients, slices with official Bambu Lab X1 Carbon profiles
- Verifies the exported `.gcode.3mf` really contains G-code, then uploads it back to Nextcloud
- **Never** watches folders, talks to the printer or starts a print

## Tools

| Tool | Purpose |
|---|---|
| `list_stl_files` | STL files and subfolders in the input folder |
| `inspect_stl(relative_path)` | Size, triangles and faces of one STL |
| `slice_stl(relative_path, quality, strength, supports, support_on_build_plate_only, orientation)` | Slice and upload a verified `.gcode.3mf` |

Outputs are kept short on purpose so assistants spend few tokens per call.

## Install (Debian 13 / Proxmox LXC)

The easiest way is the Proxmox VE Helper Script (community-scripts `orcaslicer` CT), which installs this server. Manual install:

```bash
apt install -y python3-venv xvfb libgl1 libegl1 libgtk-3-0 libwebkit2gtk-4.1-0
mkdir -p /opt/orcaslicer && cd /opt/orcaslicer
# download OrcaSlicer_Linux_AppImage_*.AppImage from the official release, then:
chmod +x OrcaSlicer.AppImage && ./OrcaSlicer.AppImage --appimage-extract && mv squashfs-root rootfs
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp server.py build_profiles.py /opt/orcaslicer/ && venv/bin/python build_profiles.py
cp orcaslicer-mcp.env.example /opt/orcaslicer_data/.env   # fill in NC_URL / NC_USER / NC_PASS
cp orcaslicer-mcp.service /etc/systemd/system/ && systemctl enable --now orcaslicer-mcp
curl -s http://127.0.0.1:8765/health
```

## Configuration

See [`orcaslicer-mcp.env.example`](orcaslicer-mcp.env.example). Use a Nextcloud **app password** limited to the account that owns the STL folder.

## Security

The Streamable HTTP endpoint (`/mcp`, port 8765) has **no authentication of its own**. Restrict it with a firewall to your MCP gateway (e.g. MCPHub, Cloudflare Access) and never expose it to the internet directly.

## License

MIT
