"""
NDFC MCP Server — v6
Nexus Dashboard 4.1.1g | On-prem @ https://10.212.212.80
Auth: X-Nd-Apikey + X-Nd-Username

What's new vs v5:
  ── New tools (28) ────────────────────────────────────────────────────────────
  Fabric        : create_fabric, delete_fabric
  Switches      : get_switch_policies, config_preview
  Config        : config_save, config_deploy (alias: deploy_config),
                  recalculate_and_deploy
  VRFs          : detach_vrf, delete_vrf
  Networks      : detach_network, delete_network
  NX-API / SSH  : exec_nxapi_bulk, exec_ssh
  Troubleshoot  : get_fabric_health
  CML (14)      : cml_list_labs, cml_get_lab, cml_create_lab, cml_start_lab,
                  cml_stop_lab, cml_wipe_lab, cml_delete_lab, cml_list_nodes,
                  cml_add_node, cml_add_link, cml_node_console, cml_start_node,
                  cml_stop_node, cml_node_definitions

  ── Improved tool implementations ─────────────────────────────────────────────
  apply_freeform      — confirmed=False gate (preview-only) / confirmed=True executes
  provision_interface — 6 types: access|trunk|loopback|port-channel|svi|routed;
                        correct nvPair keys (ACCESS_VLAN, TRUNK_ALLOWED_VLANS)
  create_vrf          — ASN omitted from template (MSD safe; ND injects it)
  attach_vrf          — MSD routing via _write_fabric(); child fabric in lanAttachList
  deploy_vrf          — time.sleep(15) post-deploy to avoid delete race condition
  detach_vrf (new)    — isAttached=False with MSD routing
  get_vrf_attachments — queries MSD, not child (child may return empty list)
  create_network      — MSD routing; uses segmentId field for used-VNI check
  attach_network      — MSD routing; adds dot1QVlan field; child fabric in lanAttachList
  deploy_network      — time.sleep(15) post-deploy
  detach_network(new) — isAttached=False with MSD routing
  get_network_attachments — queries MSD
  exec_nxapi          — https first, http fallback; JSON-RPC for config cmds,
                        ins_api for show cmds; NDFC proxy fallback on auth failure
  troubleshoot_wizard — 7 steps (adds BGP EVPN summary); 4 leafs max

  ── Kept unchanged from v5 ────────────────────────────────────────────────────
  test_connection, get_fabric_summary, get_switches, get_switch_detail,
  get_switch_ports, check_port_availability, get_topology, get_alarms,
  get_events, query_ndfc

Base URLs:
  BASE_MANAGE  = https://10.212.212.80/api/v1/manage
  BASE_NDFC    = https://10.212.212.80/appcenter/cisco/ndfc/api/v1
  BASE_ANALYZE = https://10.212.212.80/api/v1/analyze

CML:
  CML_URL      = https://10.1.1.245  (override via CML_URL env var)
"""

import os
import json
import logging
import time
import asyncio
import concurrent.futures
import httpx
from base64 import b64encode
from fastmcp import FastMCP
from dotenv import load_dotenv

load_dotenv()

# Thread pool for running blocking httpx calls without blocking the async event loop.
# FastMCP uses an async SSE server — any sync tool that blocks for >~20s causes
# the SSE connection to drop (BrokenResourceError). All slow tools run in this
# executor so the event loop stays responsive.
_executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)

# ─── Logging ──────────────────────────────────────────────────────────────────
LOG_FILE  = os.getenv("NDFC_LOG_FILE",  "ndfc_mcp.log")
LOG_LEVEL = os.getenv("NDFC_LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
log = logging.getLogger("ndfc-mcp")

# ─── Configuration ────────────────────────────────────────────────────────────
NDFC_HOST       = os.getenv("NDFC_HOST", "https://10.212.212.80")
API_KEY         = os.getenv("NDFC_API_KEY", "")
ND_USERNAME     = os.getenv("NDFC_USERNAME", "admin")
# Switch NX-API / SSH credentials — SWITCH_PASSWORD → NDFC_PASSWORD fallback
SWITCH_USERNAME = os.getenv("SWITCH_USERNAME", "")
SWITCH_PASSWORD = os.getenv("SWITCH_PASSWORD", "") or os.getenv("NDFC_PASSWORD", "")
VERIFY_SSL      = os.getenv("NDFC_VERIFY_SSL", "false").lower() == "true"

# CML credentials
CML_URL      = os.getenv("CML_URL",      "https://10.1.1.245").rstrip("/")
CML_USERNAME = os.getenv("CML_USERNAME", "admin")
CML_PASSWORD = os.getenv("CML_PASSWORD", "")

BASE_MANAGE  = f"{NDFC_HOST}/api/v1/manage"
BASE_NDFC    = f"{NDFC_HOST}/appcenter/cisco/ndfc/api/v1"
BASE_ANALYZE = f"{NDFC_HOST}/api/v1/analyze"

log.info("=" * 60)
log.info("NDFC MCP Server v6 starting")
log.info("Host       : %s", NDFC_HOST)
log.info("ND user    : %s", ND_USERNAME)
log.info("API key    : %s...%s", API_KEY[:6], API_KEY[-4:] if len(API_KEY) > 10 else "")
log.info("SW user    : %s", SWITCH_USERNAME or f"{ND_USERNAME} (fallback)")
log.info("NX-API pwd : %s", "set" if SWITCH_PASSWORD else "NOT SET — NX-API tools will fail")
log.info("CML URL    : %s  user=%s  pwd=%s",
         CML_URL, CML_USERNAME, "set" if CML_PASSWORD else "NOT SET")
log.info("Log file   : %s", os.path.abspath(LOG_FILE))
log.info("=" * 60)


# ═══════════════════════════════════════════════════════════════════════════════
# LOGGING HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def log_result(tool_name: str, data: dict | list) -> None:
    log_full = os.getenv("NDFC_LOG_FULL", "false").lower() == "true"
    if isinstance(data, dict) and "error" in data:
        log.warning("   RESULT  : ERROR — %s", data.get("error", ""))
        log.warning("   PAYLOAD :\n%s", json.dumps(data, indent=2, default=str))
        return
    if isinstance(data, list):
        log.info("   RESULT  : list — %d items", len(data))
        if data and isinstance(data[0], dict):
            log.info("   SCHEMA  : %s", list(data[0].keys())[:8])
    elif isinstance(data, dict):
        if "summary" in data:
            log.info("   RESULT  : %s", json.dumps(data["summary"], default=str))
        else:
            log.info("   RESULT  : dict — keys: %s", list(data.keys())[:10])
    if log_full:
        log.info("   FULL PAYLOAD:\n%s", json.dumps(data, indent=2, default=str))


def wrap(data: dict | list, key: str = "items") -> dict:
    """Ensure every tool returns a dict. Wraps lists as {key: [...], count: N}."""
    if isinstance(data, list):
        return {key: data, "count": len(data)}
    return data


# ═══════════════════════════════════════════════════════════════════════════════
# NDFC HTTP CORE  (API-key auth — no login token needed)
# ═══════════════════════════════════════════════════════════════════════════════

def get_headers() -> dict:
    return {
        "X-Nd-Apikey":   API_KEY,
        "X-Nd-Username": ND_USERNAME,
        "Content-Type":  "application/json",
    }


def _request(method: str, url: str, params: dict = None,
             body=None, tool_name: str = "") -> dict | list:
    log.info("─" * 50)
    log.info(">> TOOL    : %s", tool_name or "query_ndfc")
    log.info("   %s %s", method.upper(), url)
    if params:
        log.info("   PARAMS  : %s", params)
    if body:
        safe = ({k: v for k, v in body.items() if k != "password"}
                if isinstance(body, dict) else body)
        log.info("   BODY    : %s", safe)

    start = time.monotonic()
    try:
        with httpx.Client(verify=VERIFY_SSL, timeout=30) as client:
            resp = client.request(method, url, headers=get_headers(),
                                  params=params, json=body)
        ms = (time.monotonic() - start) * 1000
        log.info("   STATUS  : %s  (%.0f ms)", resp.status_code, ms)

        if resp.status_code == 200:
            data = resp.json()
            log_result(tool_name, data)
            return data

        error_map = {
            401: "Unauthorized — check NDFC_API_KEY and NDFC_USERNAME in .env",
            403: "Forbidden — API key lacks permission for this resource",
            404: f"Resource not found: {url}",
            405: f"Endpoint not supported on this NDFC version: {url}",
        }
        if resp.status_code in error_map:
            msg = error_map[resp.status_code]
            log.error("   ERROR   : %s %s", resp.status_code, msg)
            return {"error": msg, "status_code": resp.status_code}

        if resp.status_code >= 500:
            try:
                detail = resp.json()
            except Exception:
                detail = resp.text
            log.error("   ERROR   : %s Server Error — %s", resp.status_code, detail)
            return {"error": f"NDFC server error ({resp.status_code})", "detail": detail}

        # Handle other 2xx / 3xx
        try:
            return resp.json()
        except Exception:
            return {"status": "ok", "status_code": resp.status_code}

    except httpx.ConnectError:
        log.error("   ERROR   : Cannot connect to %s", NDFC_HOST)
        return {"error": f"Cannot connect to {NDFC_HOST}"}
    except httpx.TimeoutException:
        log.error("   ERROR   : Request timed out — %s", url)
        return {"error": f"Request timed out: {url}"}
    except Exception as exc:
        log.exception("   ERROR   : Unexpected — %s", exc)
        return {"error": str(exc)}


def _delete(url: str, body=None, tool_name: str = "") -> dict | list:
    """HTTP DELETE with optional body."""
    log.info("─" * 50)
    log.info(">> TOOL    : %s", tool_name)
    log.info("   DELETE %s", url)
    start = time.monotonic()
    try:
        with httpx.Client(verify=VERIFY_SSL, timeout=30) as client:
            resp = client.request("DELETE", url, headers=get_headers(), json=body)
        ms = (time.monotonic() - start) * 1000
        log.info("   STATUS  : %s  (%.0f ms)", resp.status_code, ms)
        if resp.status_code in (200, 204):
            try:
                return resp.json()
            except Exception:
                return {"status": "ok", "status_code": resp.status_code}
        return {"error": f"HTTP {resp.status_code}: {resp.text[:300]}",
                "status_code": resp.status_code}
    except Exception as exc:
        log.exception("   ERROR   : %s", exc)
        return {"error": str(exc)}


def get(path: str, base: str = None, params: dict = None,
        tool_name: str = "") -> dict | list:
    return _request("GET", f"{base or BASE_NDFC}{path}",
                    params=params, tool_name=tool_name)


def post(path: str, base: str = None, body=None,
         params: dict = None, tool_name: str = "") -> dict | list:
    return _request("POST", f"{base or BASE_NDFC}{path}",
                    params=params, body=body, tool_name=tool_name)


def delete(path: str, base: str = None, body=None,
           tool_name: str = "") -> dict | list:
    return _delete(f"{base or BASE_NDFC}{path}", body=body, tool_name=tool_name)


# ── Async wrappers — run sync HTTP helpers in thread pool so async tool
# bodies never block the event loop.  All @mcp.tool() async def functions
# call aget/apost/adelete instead of the bare sync versions.
async def aget(path: str, base: str = None, params: dict = None,
               tool_name: str = "") -> dict | list:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _executor, lambda: get(path, base, params, tool_name)
    )


async def apost(path: str, base: str = None, body=None,
                params: dict = None, tool_name: str = "") -> dict | list:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _executor, lambda: post(path, base, body, params, tool_name)
    )


async def adelete(path: str, base: str = None, body=None,
                  tool_name: str = "") -> dict | list:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _executor, lambda: delete(path, base, body, tool_name)
    )


# ═══════════════════════════════════════════════════════════════════════════════
# MSD FABRIC ROUTER
# In multi-site NDFC, VRF/Network create + attach + deploy + detach + delete
# must ALL be sent to the MSD parent fabric, NOT a child site fabric.
# Child fabric name still appears INSIDE the lanAttachList items.
# ═══════════════════════════════════════════════════════════════════════════════

_msd_cache: dict = {"name": None, "checked": False}


def _get_msd_fabric() -> str | None:
    """Return the MSD parent fabric name, or None if no MSD exists. Cached."""
    if _msd_cache["checked"]:
        return _msd_cache["name"]
    try:
        fabrics = get("/lan-fabric/rest/control/fabrics",
                      tool_name="_get_msd_fabric")
        msd = next(
            (f.get("fabricName") for f in (fabrics if isinstance(fabrics, list) else [])
             if "MSD" in (f.get("fabricType", "") + f.get("templateName", "")).upper()),
            None,
        )
        _msd_cache["name"]    = msd
        _msd_cache["checked"] = True
        log.info("   MSD     : %s", msd or "not found — single-site deployment")
        return msd
    except Exception:
        _msd_cache["checked"] = True
        return None


def _write_fabric(user_fabric: str) -> str:
    """
    Return the fabric name to use for write operations.
    On multi-site deployments this is the MSD parent; otherwise the user fabric.
    """
    msd = _get_msd_fabric()
    target = msd if msd else user_fabric
    if msd and msd != user_fabric:
        log.info("   MSD     : routing write op to MSD '%s' (user specified '%s')",
                 msd, user_fabric)
    return target


# ═══════════════════════════════════════════════════════════════════════════════
# LEAF DISCOVERY HELPER
# ═══════════════════════════════════════════════════════════════════════════════

def _sw_serial(s: dict) -> str:
    """Extract serial number — tries all known field names across NDFC versions."""
    return (s.get("serialNumber") or s.get("serialNo") or
            s.get("serial") or s.get("sn") or "")


def _sw_ip(s: dict) -> str:
    """Extract management IP — tries all known field names across NDFC versions."""
    return (s.get("ipAddress") or s.get("managementIp") or
            s.get("mgmtIp") or s.get("switchIp") or s.get("ip") or "")


def _sw_role(s: dict) -> str:
    """Extract switch role — tries all known field names across NDFC versions."""
    return (s.get("switchRole") or s.get("role") or
            s.get("deviceType") or "").lower()


def _sw_name(s: dict) -> str:
    """Extract hostname — tries all known field names across NDFC versions."""
    return (s.get("logicalName") or s.get("hostName") or
            s.get("hostname") or s.get("name") or "?")


def _get_leaf_serials(fabric_name: str) -> list[str]:
    """Return serial numbers of all leaf switches in a fabric."""
    inv = get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/inventory",
              tool_name="_get_leaf_serials")
    if not isinstance(inv, list):
        log.warning("   LEAFS   : inventory returned non-list for fabric '%s'", fabric_name)
        return []
    serials = [_sw_serial(s) for s in inv
               if _sw_serial(s) and "leaf" in _sw_role(s)]
    log.info("   LEAFS   : found %d leaf serials in fabric '%s'", len(serials), fabric_name)
    if not serials:
        log.warning("   LEAFS   : 0 leafs found — inventory schema: %s",
                    list(inv[0].keys())[:8] if inv else "empty")
    return serials


def _get_leaf_list(fabric_name: str) -> list[dict]:
    """
    Return [{name, ip, serial, role}] for all leaf switches in a fabric.
    Handles NDFC versions where ipAddress field is missing — falls back to
    the global inventory endpoint which may carry the IP under a different name.
    """
    inv = get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/inventory",
              tool_name="_get_leaf_list")
    if not isinstance(inv, list):
        return []

    leafs = []
    for s in inv:
        if "leaf" not in _sw_role(s):
            continue
        ip = _sw_ip(s)
        if not ip:
            # Last-resort: try the global inventory and match by serial or name
            log.debug("   LEAFS   : no IP in fabric inventory record, trying global scan")
        leafs.append({
            "name":   _sw_name(s),
            "ip":     ip,
            "serial": _sw_serial(s),
            "role":   _sw_role(s),
        })

    # If no IPs found at all, try the global inventory endpoint (different schema)
    if leafs and not any(l["ip"] for l in leafs):
        log.warning("   LEAFS   : fabric inventory has no IP fields — trying global inventory")
        global_inv = get("/lan-fabric/rest/inventory/switches",
                         tool_name="_get_leaf_list[global]")
        if isinstance(global_inv, list):
            # Build serial→ip map from global inventory
            ip_map = {_sw_serial(s): _sw_ip(s)
                      for s in global_inv if _sw_serial(s) and _sw_ip(s)}
            name_map = {_sw_name(s): _sw_ip(s)
                        for s in global_inv if _sw_name(s) != "?" and _sw_ip(s)}
            for leaf in leafs:
                if not leaf["ip"]:
                    leaf["ip"] = (ip_map.get(leaf["serial"]) or
                                  name_map.get(leaf["name"]) or "")

    # Filter to only leafs that have a resolvable IP
    resolved = [l for l in leafs if l["ip"]]
    log.info("   LEAFS   : %d leafs found, %d with IP for fabric '%s'",
             len(leafs), len(resolved), fabric_name)
    return resolved


# ═══════════════════════════════════════════════════════════════════════════════
# NX-API — DIRECT SWITCH CALLS
# Supports:
#   • show commands  → ins_api (cli_show_ascii)
#   • config commands → JSON-RPC (cli_conf)
# Tries HTTPS first, HTTP fallback.
# Falls back to NDFC proxy for running-config / interface / vlan / version.
# ═══════════════════════════════════════════════════════════════════════════════

def _sw_creds() -> tuple[str, str]:
    """Return (username, password) for direct switch access."""
    return (
        SWITCH_USERNAME or ND_USERNAME,
        SWITCH_PASSWORD,
    )


def _is_config_command(commands: list[str]) -> bool:
    """Detect if commands include configuration mode entry."""
    config_prefixes = ("conf t", "conf", "configure terminal", "configure")
    for cmd in commands:
        if any(cmd.lower().strip().startswith(p) for p in config_prefixes):
            return True
    return False


def _nxapi_direct(switch_ip: str, command: str,
                  cmd_type: str = "cli_show_ascii") -> dict:
    """
    Execute NX-OS CLI via NX-API.
    Uses JSON-RPC for config commands, ins_api for show commands.
    Tries HTTPS first, HTTP fallback.
    """
    if not SWITCH_PASSWORD:
        return {
            "error": ("SWITCH_PASSWORD (or NDFC_PASSWORD) not set in .env — "
                      "required for direct NX-API switch access"),
            "hint":  "Add SWITCH_PASSWORD=<switch-password> to .env",
            "switch": switch_ip, "command": command,
        }

    username, password = _sw_creds()
    use_jsonrpc = _is_config_command([command])
    last_err = ""

    for proto in ("https", "http"):
        try:
            if use_jsonrpc:
                payload = [{"jsonrpc": "2.0", "method": "cli",
                            "params": {"cmd": command, "version": 1}, "id": 1}]
                headers = {
                    "Content-Type":  "application/json-rpc",
                    "Authorization": "Basic " + b64encode(
                        f"{username}:{password}".encode()).decode(),
                }
                with httpx.Client(verify=False, timeout=6) as c:
                    resp = c.post(f"{proto}://{switch_ip}/ins",
                                  json=payload, headers=headers)
                if resp.status_code == 401:
                    last_err = (f"401 Unauthorized ({proto}) — "
                                f"check SWITCH_USERNAME/SWITCH_PASSWORD in .env")
                    continue
                if not resp.is_success:
                    last_err = f"HTTP {resp.status_code} ({proto})"; continue
                data = resp.json()
                if not isinstance(data, list):
                    data = [data]
                item = data[0] if data else {}
                if "error" in item:
                    err_info = item["error"]
                    return {"error": err_info.get("message", str(err_info)),
                            "switch": switch_ip, "command": command}
                result = item.get("result", "")
                if isinstance(result, dict):
                    result = result.get("msg") or result.get("body") or json.dumps(result)
                return {"switch": switch_ip, "command": command,
                        "output": str(result)[:4000], "source": f"nxapi-jsonrpc-{proto}"}
            else:
                payload = {"ins_api": {"version": "1.0", "type": cmd_type,
                                        "chunk": "0", "sid": "1",
                                        "input": command, "output_format": "json"}}
                with httpx.Client(verify=False, timeout=6) as c:
                    resp = c.post(f"{proto}://{switch_ip}/ins",
                                  json=payload,
                                  auth=(username, password))
                if resp.status_code == 401:
                    last_err = (f"401 Unauthorized ({proto}) — "
                                f"check SWITCH_USERNAME/SWITCH_PASSWORD in .env")
                    continue
                if not resp.is_success:
                    last_err = f"HTTP {resp.status_code} ({proto})"; continue
                data   = resp.json()
                output = data.get("ins_api", {}).get("outputs", {}).get("output", {})
                if isinstance(output, list):
                    output = output[0] if output else {}
                body = output.get("body", "")
                code = output.get("code", "")
                msg  = output.get("msg", "")
                if code not in ("200", "", None) and code != 200:
                    return {"error": f"NX-API error {code}: {msg}",
                            "switch": switch_ip, "command": command}
                return {
                    "switch":  switch_ip,
                    "command": command,
                    "output":  (body if isinstance(body, str)
                                else json.dumps(body, indent=2))[:4000],
                    "source":  f"nxapi-{proto}",
                }
        except Exception as exc:
            last_err = f"{proto}: {str(exc)[:120]}"

    return {"switch": switch_ip, "command": command,
            "error": last_err, "source": "nxapi-failed"}


def _nxapi_via_ndfc(switch_ip: str, command: str) -> dict:
    """
    NDFC-proxy fallback for show commands when direct NX-API is blocked.
    Handles: show run, show interface, show vlan, show version/hostname.
    Resolves switch serial from global inventory using all known field variants.
    """
    cmd_l = command.strip().lower()
    try:
        # Resolve serial + name from IP using all known field name variants
        switches = get("/lan-fabric/rest/inventory/switches",
                       tool_name="_nxapi_via_ndfc[inv]")
        sw = None
        if isinstance(switches, list):
            sw = next(
                (s for s in switches
                 if _sw_ip(s) == switch_ip or _sw_name(s) == switch_ip),
                None,
            )
        serial = _sw_serial(sw) if sw else ""
        name   = _sw_name(sw)   if sw else switch_ip

        if "running" in cmd_l or "run" in cmd_l:
            fabrics = get("/lan-fabric/rest/control/fabrics",
                          tool_name="_ndfc_proxy[fabrics]")
            for fab in (fabrics if isinstance(fabrics, list) else []):
                fab_name = fab.get("fabricName", "")
                if not fab_name or not serial:
                    continue
                try:
                    data = get(
                        f"/lan-fabric/rest/control/fabrics/{fab_name}"
                        f"/config-preview/{serial}",
                        tool_name="_ndfc_proxy[run_cfg]")
                    if isinstance(data, list) and data:
                        run_cfg = data[0].get("runningConfig", "")
                        if run_cfg:
                            cfg_str = ("\n".join(run_cfg)
                                       if isinstance(run_cfg, list) else str(run_cfg))
                            return {"switch": name, "command": command,
                                    "output": cfg_str, "source": "ndfc-running-config"}
                except Exception:
                    pass

        if "interface" in cmd_l and serial:
            data = get(f"/lan-fabric/rest/interface?serialNumber={serial}",
                       tool_name="_ndfc_proxy[interfaces]")
            if data:
                return {"switch": name, "command": command,
                        "output": json.dumps(data, indent=2),
                        "source": "ndfc-interfaces"}

        if ("version" in cmd_l or "hostname" in cmd_l) and sw:
            return {"switch": name, "command": command,
                    "output": json.dumps(sw, indent=2), "source": "ndfc-inventory"}

        # Live operational data (ARP, MAC, BGP, routes, NVE) cannot be proxied
        return {
            "switch": name, "command": command, "source": "ndfc-fallback",
            "error":  (
                f"Command '{command}' requires live NX-API access — "
                "NDFC has no REST equivalent for this data. "
                "Ensure the switch NX-API IP is reachable from this host "
                "and SWITCH_USERNAME/SWITCH_PASSWORD are correct in .env. "
                "Note: switch NX-API IPs are typically 10.211.211.x — "
                "not the NDFC management range 10.212.212.x."
            ),
        }
    except Exception as exc:
        return {"switch": switch_ip, "command": command,
                "error": str(exc), "source": "ndfc-fallback"}


def _is_ip_address(value: str) -> bool:
    """Return True if value looks like an IPv4 address (e.g. '10.211.211.11')."""
    import re
    return bool(re.match(r'^\d{1,3}(\.\d{1,3}){3}$', value.strip()))


# Small in-process cache: hostname/name → resolved IP, avoids repeated inventory scans
_name_to_ip_cache: dict = {}


def _resolve_switch_ip(name_or_ip: str) -> str:
    """
    If name_or_ip is already an IP address, return it unchanged.
    Otherwise treat it as a switch hostname and look it up in the NDFC
    inventory to find the management IP.  Returns the original value
    unchanged if the lookup fails (so the caller sees a meaningful error).
    """
    if _is_ip_address(name_or_ip):
        return name_or_ip

    # Check cache first
    if name_or_ip in _name_to_ip_cache:
        cached = _name_to_ip_cache[name_or_ip]
        log.info("   RESOLVE : '%s' → %s (cached)", name_or_ip, cached)
        return cached

    log.info("   RESOLVE : '%s' is not an IP — scanning inventory for match", name_or_ip)
    try:
        switches = get("/lan-fabric/rest/inventory/switches",
                       tool_name="_resolve_switch_ip[inv]")
        if isinstance(switches, list):
            # Match on hostname / logicalName / name fields
            match = next(
                (s for s in switches
                 if _sw_name(s).lower() == name_or_ip.lower()),
                None,
            )
            if match:
                ip = _sw_ip(match)
                if ip:
                    _name_to_ip_cache[name_or_ip] = ip
                    log.info("   RESOLVE : '%s' → %s (from inventory)", name_or_ip, ip)
                    return ip
                log.warning("   RESOLVE : found '%s' in inventory but it has no IP field",
                             name_or_ip)
            else:
                log.warning("   RESOLVE : '%s' not found in inventory — "
                             "pass a numeric IP (e.g. 10.211.211.11) instead",
                             name_or_ip)
    except Exception as exc:
        log.warning("   RESOLVE : inventory lookup failed — %s", exc)

    # Return original so the downstream error message is meaningful
    return name_or_ip


def _nxapi_smart(switch_ip: str, command: str,
                 cmd_type: str = "cli_show_ascii") -> dict:
    """
    Try direct NX-API; fall back to NDFC proxy on auth/connectivity failure.
    Automatically resolves switch hostnames (e.g. 'leaf1') to IPs via
    the NDFC inventory before attempting the connection.
    """
    # Resolve hostname → IP so 'leaf1' works as well as '10.211.211.11'
    resolved_ip = _resolve_switch_ip(switch_ip)
    if resolved_ip != switch_ip:
        log.info("   NX-API  : resolved '%s' → %s", switch_ip, resolved_ip)

    result = _nxapi_direct(resolved_ip, command, cmd_type)
    if "error" not in result:
        # Add the original name to the result for readability
        result.setdefault("switch_name", switch_ip)
        return result

    direct_err = result.get("error", "")
    log.warning("   NX-API  : direct failed (%s) — trying NDFC proxy", direct_err[:80])
    fallback = _nxapi_via_ndfc(resolved_ip, command)
    fallback["direct_error"] = direct_err
    # Surface the original name so the caller sees 'leaf1' not '10.211.211.11'
    fallback.setdefault("switch_name", switch_ip)
    return fallback


# ═══════════════════════════════════════════════════════════════════════════════
# CML HTTP CORE
# ═══════════════════════════════════════════════════════════════════════════════

_cml_token: dict = {"token": None}


def _cml_authenticate() -> str:
    """Authenticate to CML and return bearer token. Cached until failure."""
    if _cml_token["token"]:
        return _cml_token["token"]
    try:
        with httpx.Client(verify=False, timeout=20) as c:
            resp = c.post(
                f"{CML_URL}/api/v0/authenticate",
                json={"username": CML_USERNAME, "password": CML_PASSWORD},
            )
            resp.raise_for_status()
            token = resp.json()
            _cml_token["token"] = token
            return token
    except Exception as exc:
        raise RuntimeError(f"CML authentication failed: {exc}") from exc


def _cml_request(method: str, path: str, body=None, retry: bool = True):
    """Authenticated CML REST call. Auto-retries once on 401."""
    token = _cml_authenticate()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        with httpx.Client(verify=False, timeout=30) as c:
            resp = c.request(method, f"{CML_URL}{path}", headers=headers, json=body)
        if resp.status_code == 401 and retry:
            _cml_token["token"] = None
            return _cml_request(method, path, body, retry=False)
        if resp.is_error:
            return {"error": f"CML {resp.status_code} {method} {path}: {resp.text[:400]}"}
        try:
            return resp.json()
        except Exception:
            return {"status": "ok", "status_code": resp.status_code}
    except Exception as exc:
        return {"error": str(exc)}


def cml_get(path: str):    return _cml_request("GET",    path)
def cml_post(path: str, body=None): return _cml_request("POST", path, body)
def cml_put(path: str, body=None):  return _cml_request("PUT",  path, body)
def cml_del(path: str):    return _cml_request("DELETE", path)


# ═══════════════════════════════════════════════════════════════════════════════
# PORT CLASSIFICATION HELPERS  (unchanged from v5)
# ═══════════════════════════════════════════════════════════════════════════════

FABRIC_POLICIES = {
    "int_fabric_num", "int_fabric_ipv6_num", "int_fabric_unnum",
    "int_vpc_peer_link", "int_vpc_peer_keep",
    "int_fabric_loopback", "int_nve", "int_mgmt",
}
HOST_POLICIES = {
    "int_access_host", "int_trunk_host", "int_routed_host", "int_l3_port",
}


def _classify_port_role(port: dict) -> str:
    name   = port.get("ifName", "")
    policy = port.get("policy", "").lower()
    iftype = port.get("ifType", "").upper()

    if "LOOPBACK" in iftype or name.startswith("Loopback"): return "fabric"
    if "VLAN"     in iftype or name.startswith("Vlan"):     return "vlan"
    if "NVE"      in iftype or name.lower().startswith("nve"): return "fabric"
    if name.startswith("mgmt"):                              return "fabric"
    if port.get("portChannel"):                              return "pc_member"

    if policy:
        for prefix in FABRIC_POLICIES:
            if policy.startswith(prefix): return "fabric"
        for prefix in HOST_POLICIES:
            if policy.startswith(prefix): return "host"
        return "unknown"
    return "free"


def _port_verdict(port: dict) -> dict:
    role = _classify_port_role(port)
    VERDICTS = {
        "free":      ("free",    True,
                      "No policy assigned — port is available to provision"),
        "host":      ("in_use",  False,
                      f"Already configured as host port (policy: {port.get('policy')})"),
        "fabric":    ("blocked", False,
                      f"Fabric infrastructure port ({port.get('policy') or port.get('ifType')}) — DO NOT MODIFY"),
        "pc_member": ("blocked", False,
                      f"Member of port-channel {port.get('portChannel')} — configure the PC instead"),
        "vlan":      ("blocked", False,
                      "SVI / VLAN interface — not a physical port"),
        "unknown":   ("warn",    False,
                      f"Unrecognised policy '{port.get('policy')}' — manual review needed"),
    }
    verdict_key, safe, reason = VERDICTS.get(role, ("warn", False, "Unknown port state"))
    return {
        "ifName":            port.get("ifName"),
        "ifType":            port.get("ifType"),
        "role":              role,
        "verdict":           verdict_key,
        "safe_to_provision": safe,
        "reason":            reason,
        "adminState":        port.get("adminState"),
        "operState":         port.get("operState"),
        "current_policy":    port.get("policy"),
        "vlan":              port.get("vlan"),
        "portChannel":       port.get("portChannel"),
        "overlayNetwork":    port.get("overlayNetwork"),
        "description":       port.get("description"),
    }


def _next_steps(verdict: str, port: dict) -> list[str]:
    if verdict == "free":
        return [
            f"Port {port['ifName']} is free — proceed with provision_interface()",
            "if_type options: 'access' (single VLAN), 'trunk' (multi-VLAN), 'loopback', 'port-channel', 'svi', 'routed'",
            "After provisioning call deploy_interface() to push config to device",
        ]
    if verdict == "in_use":
        return [
            f"Port {port['ifName']} already has policy '{port.get('policy')}' assigned",
            "Remove existing policy first via NDFC UI or API before reusing",
            "Do NOT overwrite without confirming — live traffic may be affected",
        ]
    if verdict == "blocked":
        return [
            f"Port {port['ifName']} is fabric infrastructure — DO NOT MODIFY",
            "Modifying this port could bring down spine connectivity or vPC peering",
            "Choose a different port",
        ]
    if verdict == "warn":
        return [
            f"Port {port['ifName']} has unrecognised policy '{port.get('policy')}'",
            "Review manually in NDFC before proceeding",
        ]
    return []


def _fetch_and_normalise_ports(fabric_name: str,
                               serial_number: str) -> tuple[list[dict], str]:
    """Fetch all ports for a switch and normalise into a flat list."""
    def norm_admin(val: str) -> str:
        v = (val or "").lower().strip()
        return ("up"   if v in ("true",  "up")   else
                "down" if v in ("false", "down", "administratively down", "admin down")
                else v or "unknown")

    grouped = get("/lan-fabric/rest/interface",
                  params={"serialNumber": serial_number},
                  tool_name="_fetch_ports[policy-grouped]")

    if not isinstance(grouped, list):
        return [], "none"

    ports: list[dict] = []
    for group in grouped:
        policy_name = group.get("policy", "")
        for iface in group.get("interfaces", []):
            nv   = iface.get("nvPairs") or {}
            name = (iface.get("ifName") or nv.get("INTF_NAME", "")).strip()
            if not name:
                continue
            nl = name.lower()
            if   nl.startswith("loopback"):                             iftype = "loopback"
            elif nl.startswith("nve"):                                  iftype = "nve"
            elif nl.startswith("vlan"):                                 iftype = "svi"
            elif nl.startswith("port-channel") or nl.startswith("po"): iftype = "port-channel"
            elif nl.startswith("mgmt"):                                 iftype = "mgmt"
            elif nl.startswith("ethernet"):                             iftype = "ethernet"
            else:                                                       iftype = ""

            ports.append({
                "ifName":       name,
                "ifType":       iftype,
                "adminState":   norm_admin(nv.get("ADMIN_STATE", "")),
                "operState":    "unknown",
                "speed":        nv.get("SPEED", ""),
                "description":  nv.get("DESC", ""),
                "policy":       policy_name,
                "vlan":         nv.get("ACCESS_VLAN", nv.get("VLAN", "")),
                "portChannel":  "",
                "isConfigured": bool(policy_name),
            })

    log.info("   FETCH   : %d total ports from %d policy groups",
             len(ports), len(grouped))

    seen, deduped = set(), []
    for p in ports:
        if p["ifName"] and p["ifName"] not in seen:
            seen.add(p["ifName"]); deduped.append(p)

    def sort_key(p):
        n = p["ifName"]
        if n.startswith("mgmt"):      return (0, 0, 0, n)
        if n.startswith("Ethernet"):
            parts = n.replace("Ethernet", "").split("/")
            try: return (1, int(parts[0]), int(parts[1]) if len(parts) > 1 else 0, n)
            except ValueError: return (1, 0, 0, n)
        if n.lower().startswith("port-channel") or n.startswith("Po"):
            num = "".join(filter(str.isdigit, n)); return (2, int(num) if num else 0, 0, n)
        if n.startswith("Vlan"):
            num = "".join(filter(str.isdigit, n)); return (3, int(num) if num else 0, 0, n)
        if n.lower().startswith("loopback"): return (4, 0, 0, n)
        if n.lower().startswith("nve"):      return (5, 0, 0, n)
        return (9, 0, 0, n)

    deduped.sort(key=sort_key)
    return deduped, "ndfc/interface"


# ═══════════════════════════════════════════════════════════════════════════════
# VRF PAYLOAD BUILDER  (ASN intentionally omitted — MSD injects it)
# ═══════════════════════════════════════════════════════════════════════════════

def _build_vrf_template_config(vrf_name: str, seg_id: int,
                                vlan_id: int, description: str = "") -> str:
    return json.dumps({
        "advertiseDefaultRouteFlag":       "true",
        "vrfVlanId":                       str(vlan_id),
        "isRPExternal":                    "false",
        "bgpLogNeighborChange":            "false",
        "vrfDescription":                  description,
        "isV6RPExternal":                  "false",
        "vrfSegmentId":                    str(seg_id),
        "maxBgpPaths":                     "1",
        "maxIbgpPaths":                    "2",
        "bgpAsOverride":                   "false",
        "bgpDisablePeerAsCheck":           "false",
        "ipv6LinkLocalFlag":               "true",
        "vrfRouteMap":                     "fabric-rmap-redist-subnet",
        "trmV6Enabled":                    "false",
        "bgpAllowAsInNum":                 "3",
        "dsVni":                           "",
        "ipv6MulticastGroup":              "",
        "ENABLE_NETFLOW":                  "false",
        "configureStaticDefaultRouteFlag": "true",
        "deviceSupportL3VniNoVlan":        "false",
        "tag":                             "12345",
        "trmBGWMSiteEnabled":              "false",
        "nveId":                           "1",
        "mvpnInterAs":                     "false",
        "enableL3VniNoVlan":               "false",
        "bgpSoftReconfigAlways":           "false",
        "bgpAllowAsIn":                    "false",
        "NETFLOW_MONITOR":                 "",
        "v6VrfRouteMap":                   "fabric-rmap-redist-subnet",
        "bgpPassword":                     "",
        "isV6RPAbsent":                    "false",
        "mtu":                             "9216",
        "multicastGroup":                  "",
        "rpV6Address":                     "",
        "isRPAbsent":                      "false",
        "advertiseHostRouteFlag":          "true",
        "vrfVlanName":                     "",
        "trmEnabled":                      "false",
        "enableBgpBestPathEcmp":           "false",
        "vrfIntfDescription":              "",
        "vrfName":                         vrf_name,
    })


# ═══════════════════════════════════════════════════════════════════════════════
# NETWORK PAYLOAD BUILDER
# ═══════════════════════════════════════════════════════════════════════════════

def _build_network_template_config(vlan_id: int, vni: int,
                                    gateway_ip: str = "",
                                    description: str = "",
                                    is_layer2: bool = False) -> str:
    return json.dumps({
        "gatewayIpAddress":         gateway_ip if not is_layer2 else "",
        "gatewayIpV6Address":       "",
        "vlanName":                 f"VLAN{vlan_id}",
        "intfDescription":          description,
        "mtu":                      "9216",
        "tag":                      "12345",
        "vlanId":                   str(vlan_id),
        "vni":                      str(vni),
        "suppressArp":              "false",
        "enableIR":                 "false",
        "trmEnabled":               "false",
        "rtBothAuto":               "false",
        "enableBdIsis":             "false",
        "enableBgpCommunitiesFlag": "false",
        "isLayer2Only":             "true" if is_layer2 else "false",
        "vrfDhcp":                  "",
        "vrfDhcp2":                 "",
        "vrfDhcp3":                 "",
        "loopbackId":               "",
        "mcastGroup":               "",
        "dhcpServerAddr1":          "",
        "dhcpServerAddr2":          "",
        "dhcpServerAddr3":          "",
        "multicastGroupAddress":    "",
        "trmBGWMSiteEnabled":       "false",
        "ENABLE_NETFLOW":           "false",
        "NETFLOW_MONITOR":          "",
        "nveId":                    "1",
        "segmentId":                str(vni),
    })


# ═══════════════════════════════════════════════════════════════════════════════
# MCP SERVER
# ═══════════════════════════════════════════════════════════════════════════════

mcp = FastMCP("ndfc")


# ──────────────────────────────────────────────────────────────────────────────
# CONNECTIVITY
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def test_connection() -> dict:
    """Verify connectivity and auth to NDFC. Returns fabric + switch counts."""
    fabrics  = await aget("/fabricsSummaryBrief", base=BASE_MANAGE,
                   tool_name="test_connection[fabrics]")
    switches = await aget("/inventory/switches/summary", base=BASE_MANAGE,
                   tool_name="test_connection[switches]")
    ok = "error" not in str(fabrics) and "error" not in str(switches)
    return {
        "status":         "ok" if ok else "error",
        "host":           NDFC_HOST,
        "fabric_count":   len(fabrics) if isinstance(fabrics, list) else fabrics,
        "switch_summary": switches,
    }


# ──────────────────────────────────────────────────────────────────────────────
# FABRIC
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def get_fabrics() -> dict:
    """List all fabrics — name, type, template, replication mode, ASN, status."""
    data = await aget("/fabricsSummaryBrief", base=BASE_MANAGE, tool_name="get_fabrics")
    # This NDFC version wraps the list: {"fabrics": [...]} — unwrap it
    if isinstance(data, dict) and "fabrics" in data:
        data = data["fabrics"]
    if isinstance(data, list):
        return {
            "count": len(data),
            "fabrics": [
                {
                    "name":        f.get("fabricName") or f.get("name"),
                    "type":        f.get("fabricType") or f.get("type"),
                    "template":    f.get("fabricTemplate") or f.get("templateName"),
                    "replication": f.get("replicationMode"),
                    "asn":         f.get("asn") or f.get("bgpAsn"),
                    "status":      f.get("operStatus") or f.get("status"),
                }
                for f in data
            ],
        }
    return data


@mcp.tool()
async def get_fabric_detail(fabric_name: str) -> dict:
    """
    Full configuration detail for one fabric.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    return await aget(f"/lan-fabric/rest/control/fabrics/{fabric_name}",
               tool_name="get_fabric_detail")


@mcp.tool()
async def get_fabric_summary(fabric_name: str) -> dict:
    """
    Health summary — switch count, operStatus, pending changes.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    return await aget(f"/lan-fabric/rest/control/fabrics/{fabric_name}/summary",
               tool_name="get_fabric_summary")


@mcp.tool()
async def create_fabric(
    fabric_name: str,
    template_name: str = "Easy_Fabric",
    bgp_asn: str = "65001",
    loopback0_range: str = "10.0.0.0/22",
    loopback1_range: str = "10.1.0.0/22",
    subnet_range: str = "10.100.0.0/16",
    replication_mode: str = "Ingress",
    anycast_gw_mac: str = "2020.0000.00aa",
    nv_pairs_override: dict = None,
) -> dict:
    """
    Create a new NDFC fabric.

    template_name options:
      Easy_Fabric   — VXLAN BGP EVPN (default)
      Classic_LAN   — Traditional LAN
      External      — External / border fabric
      MSD_Fabric    — Multi-site domain parent

    Args:
        fabric_name:       New fabric name
        template_name:     Fabric template (see above)
        bgp_asn:           BGP ASN (e.g. '65001')
        loopback0_range:   Loopback0 IP pool (e.g. '10.0.0.0/22')
        loopback1_range:   Loopback1 / VTEP IP pool
        subnet_range:      Underlay subnet pool
        replication_mode:  'Ingress' or 'Multicast'
        anycast_gw_mac:    Anycast gateway MAC
        nv_pairs_override: Pass raw nvPairs dict to skip all defaults above
    """
    nv = nv_pairs_override or {
        "FABRIC_NAME":             fabric_name,
        "BGP_AS":                  bgp_asn,
        "LOOPBACK0_IP_RANGE":      loopback0_range,
        "LOOPBACK1_IP_RANGE":      loopback1_range,
        "SUBNET_RANGE":            subnet_range,
        "REPLICATION_MODE":        replication_mode,
        "ANYCAST_GW_MAC":          anycast_gw_mac,
        "AUTO_SYMMETRIC_VRF_LITE": "false",
        "ENABLE_PVLAN":            "false",
        "ENABLE_FABRIC_VPC_DOMAIN_ID": "false",
    }
    result = await apost(
        f"/lan-fabric/rest/control/fabrics/{fabric_name}/{template_name}",
        body=nv, tool_name="create_fabric",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":     "created",
            "fabricName": fabric_name,
            "template":   template_name,
            "bgpAsn":     nv.get("BGP_AS"),
            "next_step":  (f"Fabric '{fabric_name}' created. "
                           "Add switches via NDFC inventory discovery."),
        })
    log_result("create_fabric", result)
    return result


@mcp.tool()
async def delete_fabric(fabric_name: str) -> dict:
    """
    Delete an NDFC fabric. All switches must be removed first.

    Args:
        fabric_name: Fabric name to delete
    """
    result = await adelete(f"/lan-fabric/rest/control/fabrics/{fabric_name}",
                    tool_name="delete_fabric")
    if isinstance(result, dict) and "error" not in result:
        result.update({"status": "deleted", "fabricName": fabric_name})
    log_result("delete_fabric", result)
    return result


# ──────────────────────────────────────────────────────────────────────────────
# SWITCHES
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def get_switches(fabric_name: str = None) -> dict:
    """
    List switches. Optionally filter by fabric.
    Returns hostname, IP, role, model, serial, NX-OS version,
    CPU, memory, health, sync status, uptime.

    Args:
        fabric_name: Optional — filter to one fabric (e.g. 'site1')
    """
    path = "/lan-fabric/rest/inventory/switches"
    if fabric_name:
        path += f"?fabricName={fabric_name}"
    data = await aget(path, tool_name="get_switches")
    if isinstance(data, list):
        return {
            "count": len(data),
            "switches": [
                {
                    "hostname":    _sw_name(s),
                    "ip":          _sw_ip(s),
                    "role":        _sw_role(s),
                    "model":       s.get("model"),
                    "serial":      _sw_serial(s),
                    "version":     s.get("release") or s.get("nxosVersion") or s.get("version"),
                    "fabric":      s.get("fabricName") or s.get("fabric"),
                    "status":      s.get("operStatus") or s.get("status"),
                    "sync_status": s.get("ccStatus") or s.get("syncStatus"),
                    "cpu":         s.get("cpuUsage"),
                    "mem":         s.get("memoryUsage"),
                    "health":      s.get("health"),
                    "uptime":      s.get("upTimeStr") or s.get("upTime"),
                }
                for s in data
            ],
        }
    return data


@mcp.tool()
async def get_switch_detail(serial_number: str, fabric_name: str = None) -> dict:
    """
    Full detail for one switch by serial number.
    Provide fabric_name to speed up the lookup; it is optional but recommended.

    Args:
        serial_number: Switch serial number (e.g. 'FDO12345ABC')
        fabric_name:   Fabric the switch belongs to (optional — speeds up lookup)
    """
    # Try direct per-serial path first (works on some NDFC versions)
    result = await aget(f"/lan-fabric/rest/inventory/switches/{serial_number}",
                 tool_name="get_switch_detail[direct]")
    if "error" not in result:
        return result

    # Fallback: scan inventory list and match by serialNumber
    log.info("   FALLBACK : serial path returned 404 — scanning inventory list")
    path = "/lan-fabric/rest/inventory/switches"
    if fabric_name:
        path += f"?fabricName={fabric_name}"
    switches = await aget(path, tool_name="get_switch_detail[scan]")
    if isinstance(switches, list):
        match = next(
            (s for s in switches
             if (s.get("serialNumber") or s.get("serial") or s.get("serialNo", ""))
                == serial_number),
            None,
        )
        if match:
            log.info("   FOUND    : serial %s in inventory scan", serial_number)
            return match
    # Nothing found — return the original 404 error
    return result


@mcp.tool()
async def get_switch_policies(serial_number: str) -> dict:
    """
    List all NDFC policies applied to a switch.
    Useful for auditing freeform config and template policies.

    Args:
        serial_number: Switch serial number
    """
    # Try with /all suffix first (NDFC 12.x standard path)
    data = await aget(f"/lan-fabric/rest/control/policies/switches/{serial_number}/all",
               tool_name="get_switch_policies[/all]")
    if "error" in data:
        # Fallback: same path without /all (some NDFC versions)
        log.info("   FALLBACK : /all returned %s — trying without /all suffix",
                 data.get("status_code", "error"))
        data = await aget(f"/lan-fabric/rest/control/policies/switches/{serial_number}",
                   tool_name="get_switch_policies[no-suffix]")
    log_result("get_switch_policies", data)
    return wrap(data, key="policies")


@mcp.tool()
async def config_preview(fabric_name: str, serial_number: str) -> dict:
    """
    Get the pending configuration diff for a switch before deploying.
    Shows what NDFC will push on the next config-deploy.

    Args:
        fabric_name:   Fabric the switch belongs to
        serial_number: Switch serial number
    """
    data = await aget(
        f"/lan-fabric/rest/control/fabrics/{fabric_name}/config-preview/{serial_number}",
        tool_name="config_preview",
    )
    log_result("config_preview", data)
    return data


# ──────────────────────────────────────────────────────────────────────────────
# PORTS
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def get_switch_ports(fabric_name: str, serial_number: str) -> dict:
    """
    List every port on a switch with availability classification.
    Returns: ports (all), available_ports (free only), summary (counts).

    Port roles: free | host | fabric | pc_member | vlan | unknown

    Args:
        fabric_name:   Fabric the switch belongs to (e.g. 'site1')
        serial_number: Switch serial number (e.g. 'FDO12345ABC')
    """
    log.info("─" * 50)
    log.info(">> TOOL    : get_switch_ports  fabric=%s  serial=%s",
             fabric_name, serial_number)

    ports, used_endpoint = _fetch_and_normalise_ports(fabric_name, serial_number)
    if not ports:
        return {"error": "No data returned from interface endpoint",
                "serial_number": serial_number, "fabric_name": fabric_name}

    classified = []
    for p in ports:
        v = _port_verdict(p)
        p.update({
            "role":              v["role"],
            "verdict":           v["verdict"],
            "safe_to_provision": v["safe_to_provision"],
            "verdict_reason":    v["reason"],
        })
        classified.append(p)

    available = [
        {"ifName": p["ifName"], "ifType": p["ifType"],
         "adminState": p["adminState"], "operState": p["operState"],
         "speed": p["speed"], "description": p["description"]}
        for p in classified if p["verdict"] == "free"
    ]

    role_counts: dict = {}
    for p in classified:
        role_counts[p["role"]] = role_counts.get(p["role"], 0) + 1

    summary = {
        "total":           len(classified),
        "provisionable":   len(available),
        "in_use":          role_counts.get("host",      0),
        "fabric_blocked":  role_counts.get("fabric",    0),
        "pc_members":      role_counts.get("pc_member", 0),
        "vlan_svis":       role_counts.get("vlan",      0),
        "unknown_policy":  role_counts.get("unknown",   0),
        "admin_up":        sum(1 for p in classified if p["adminState"] == "up"),
        "source_endpoint": used_endpoint,
    }

    compact = [
        {"ifName": p["ifName"], "ifType": p["ifType"], "role": p["role"],
         "verdict": p["verdict"], "adminState": p["adminState"],
         "policy": p["policy"], "description": p["description"], "vlan": p["vlan"]}
        for p in classified
    ]

    result = {
        "serial_number":   serial_number,
        "fabric_name":     fabric_name,
        "summary":         summary,
        "available_ports": available,
        "ports":           compact,
    }
    log.info("   RESULT  : total=%d  provisionable=%d  in_use=%d  blocked=%d",
             summary["total"], summary["provisionable"],
             summary["in_use"], summary["fabric_blocked"])
    return result


@mcp.tool()
async def check_port_availability(fabric_name: str, serial_number: str,
                            port_name: str) -> dict:
    """
    Safety gate — check whether a specific port can be provisioned.
    Always call this BEFORE provision_interface.

    Verdicts: free | in_use | blocked | warn | not_found

    Args:
        fabric_name:   Fabric the switch belongs to
        serial_number: Switch serial number
        port_name:     Interface name (e.g. 'Ethernet1/10' or '1/10')
    """
    log.info("─" * 50)
    log.info(">> TOOL    : check_port_availability  port=%s  serial=%s",
             port_name, serial_number)

    ports, used_endpoint = _fetch_and_normalise_ports(fabric_name, serial_number)
    if not ports:
        return {"error": "Could not retrieve ports from NDFC",
                "serial_number": serial_number, "port_name": port_name}

    def normalise(name: str) -> str:
        n, nl = name.strip(), name.strip().lower()
        if nl.startswith("ethernet"):       return "Ethernet" + n[len("ethernet"):]
        if n[0].isdigit():                  return f"Ethernet{n}"
        if nl.startswith("e") and "/" in n: return f"Ethernet{n[1:]}"
        return n

    search  = normalise(port_name).lower()
    matched = next((p for p in ports if p["ifName"].lower() == search), None)

    if matched is None:
        similar = [p["ifName"] for p in ports
                   if search.split("/")[-1] in p["ifName"]][:5]
        return {
            "port_name": port_name, "verdict": "not_found",
            "safe_to_provision": False,
            "reason": f"Port '{port_name}' not found on this switch.",
            "suggestion": f"Did you mean: {similar}" if similar else "Check port name.",
            "serial_number": serial_number, "fabric_name": fabric_name,
        }

    verdict = _port_verdict(matched)
    return {
        **verdict,
        "serial_number":   serial_number,
        "fabric_name":     fabric_name,
        "source_endpoint": used_endpoint,
        "next_steps":      _next_steps(verdict["verdict"], matched),
    }


# ──────────────────────────────────────────────────────────────────────────────
# INTERFACES
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def get_interfaces(serial_number: str = None, fabric_name: str = None) -> dict:
    """
    Interface overview. Filter by switch serial or fabric.

    Args:
        serial_number: Filter to one switch (optional)
        fabric_name:   Filter to one fabric (optional)
    """
    params = []
    if serial_number: params.append(f"serialNumber={serial_number}")
    if fabric_name:   params.append(f"fabricName={fabric_name}")
    path = "/lan-fabric/rest/interface" + ("?" + "&".join(params) if params else "")
    data = await aget(path, tool_name="get_interfaces")
    return {"count": len(data) if isinstance(data, list) else 0, "interfaces": data}


@mcp.tool()
async def provision_interface(
    fabric_name: str,
    serial_number: str,
    interface_name: str,
    if_type: str,
    vlan_id: int = None,
    allowed_vlans: str = "",
    vrf_name: str = "",
    ip_address: str = "",
    description: str = "",
    admin_up: bool = True,
    member_interfaces: list[str] = None,
    speed: str = "Auto",
    mtu: int = 9216,
) -> dict:
    """
    Stage an interface policy on a switch. Call deploy_interface after.

    if_type values:
      access       — int_access_host. Requires vlan_id.
      trunk        — int_trunk_host.  Provide allowed_vlans (e.g. '100,200-300').
      loopback     — int_loopback.    Provide ip_address ('10.1.1.1/32') + vrf_name.
      port-channel — int_port_channel_trunk_host. Provide member_interfaces list.
      svi          — int_vlan. Provide ip_address + vrf_name.
      routed       — int_routed_host. Provide ip_address + vrf_name.

    Args:
        fabric_name:       Fabric the switch belongs to
        serial_number:     Switch serial number
        interface_name:    Interface name (e.g. 'Ethernet1/1', 'Loopback10', 'Vlan100')
        if_type:           Interface type — see above
        vlan_id:           VLAN ID for access ports or SVI
        allowed_vlans:     Allowed VLAN range for trunk/port-channel
        vrf_name:          VRF name for loopback / SVI / routed
        ip_address:        IP/prefix (e.g. '10.1.1.1/32') for loopback / SVI / routed
        description:       Interface description
        admin_up:          True = no shutdown (default)
        member_interfaces: List of member ports for port-channel
        speed:             Port speed for access ports (default 'Auto')
        mtu:               MTU for SVI (default 9216)
    """
    policy_map = {
        "access":       "int_access_host",
        "trunk":        "int_trunk_host",
        "loopback":     "int_loopback",
        "port-channel": "int_port_channel_trunk_host",
        "svi":          "int_vlan",
        "routed":       "int_routed_host",
    }
    policy = policy_map.get(if_type.lower())
    if not policy:
        return {
            "error": (f"Unknown if_type '{if_type}'. "
                      "Use: access, trunk, loopback, port-channel, svi, routed")
        }

    it = if_type.lower()

    if it == "loopback":
        iface_type = "INTERFACE_LOOPBACK"
        ip_parts = (ip_address or "").split("/")
        nv = {
            "IP":          ip_parts[0] if ip_parts else "",
            "PREFIX":      ip_parts[1] if len(ip_parts) > 1 else "32",
            "VRF":         vrf_name or "",
            "ADMIN_STATE": "true" if admin_up else "false",
            "DESC":        description,
        }
    elif it == "trunk":
        iface_type = "INTERFACE_ETHERNET"
        nv = {
            "TRUNK_ALLOWED_VLANS":   allowed_vlans or (str(vlan_id) if vlan_id else "all"),
            "ADMIN_STATE":           "true" if admin_up else "false",
            "DESC":                  description,
            "MTU":                   "jumbo",
            "BPDUGUARD_ENABLED":     "no",
            "PORTTYPE_FAST_ENABLED": "true",
        }
    elif it == "access":
        iface_type = "INTERFACE_ETHERNET"
        nv = {
            "ACCESS_VLAN":           str(vlan_id or "1"),
            "ADMIN_STATE":           "true" if admin_up else "false",
            "DESC":                  description,
            "MTU":                   "jumbo",
            "SPEED":                 speed or "Auto",
            "BPDUGUARD_ENABLED":     "yes",
            "PORTTYPE_FAST_ENABLED": "true",
        }
    elif it == "port-channel":
        iface_type = "INTERFACE_PORT_CHANNEL"
        nv = {
            "ALLOWED_VLANS":     allowed_vlans or (str(vlan_id) if vlan_id else "all"),
            "ADMIN_STATE":       "true" if admin_up else "false",
            "DESC":              description,
            "MTU":               "jumbo",
            "PC_MODE":           "active",
            "MEMBER_INTERFACES": " ".join(member_interfaces or []),
        }
    elif it == "svi":
        iface_type = "INTERFACE_VLAN"
        ip_parts = (ip_address or "").split("/")
        nv = {
            "IP":          ip_parts[0] if ip_parts else "",
            "PREFIX":      ip_parts[1] if len(ip_parts) > 1 else "24",
            "VRF":         vrf_name or "",
            "ADMIN_STATE": "true" if admin_up else "false",
            "DESC":        description,
            "MTU":         str(mtu or 9216),
        }
    elif it == "routed":
        iface_type = "INTERFACE_ETHERNET"
        ip_parts = (ip_address or "").split("/")
        nv = {
            "IP":          ip_parts[0] if ip_parts else "",
            "PREFIX":      ip_parts[1] if len(ip_parts) > 1 else "30",
            "VRF":         vrf_name or "",
            "ADMIN_STATE": "true" if admin_up else "false",
            "DESC":        description,
            "MTU":         "jumbo",
        }
    else:
        iface_type = "INTERFACE_ETHERNET"
        nv = {"ADMIN_STATE": "true" if admin_up else "false", "DESC": description}

    body = [{
        "ifName":        interface_name,
        "fabricName":    fabric_name,
        "serialNumber":  serial_number,
        "interfaceType": iface_type,
        "policy":        policy,
        "nvPairs":       nv,
    }]

    result = await apost(
        f"/lan-fabric/rest/control/fabrics/{fabric_name}/interfaces",
        body=body, tool_name="provision_interface",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":    "provisioned",
            "interface": interface_name,
            "type":      if_type,
            "next_step": (f"Interface '{interface_name}' staged. "
                          f"Call deploy_interface(fabric_name='{fabric_name}', "
                          f"serial_number='{serial_number}') to push to device."),
        })
    log_result("provision_interface", result)
    return result


@mcp.tool()
async def deploy_interface(fabric_name: str, serial_number: str) -> dict:
    """
    Deploy all staged interface changes for a switch to the device.
    Run after provision_interface to make the changes live.

    Args:
        fabric_name:   Fabric the switch belongs to
        serial_number: Switch serial number
    """
    body   = {"serialNumbers": [serial_number]}
    result = await apost(
        f"/lan-fabric/rest/control/fabrics/{fabric_name}/interfaces/deploy",
        body=body, tool_name="deploy_interface",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({"status": "deployed", "fabric": fabric_name, "serial": serial_number})
    log_result("deploy_interface", result)
    return result


# ──────────────────────────────────────────────────────────────────────────────
# FREEFORM CONFIG + CONFIG LIFECYCLE
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def apply_freeform(
    fabric_name: str,
    serial_number: str,
    config_text: str,
    description: str = "",
    confirmed: bool = False,
) -> dict:
    """
    Push raw NX-OS configuration via NDFC's switch_freeform policy.

    ⚠️  LAST RESORT — use only when no NDFC REST API or template covers the
    required config (complex policy-map, QoS, spanning-tree, vPC domain params,
    DHCP relay, etc.). For access/trunk ports use provision_interface instead.

    Two-step safety flow:
      Step 1: Call with confirmed=False (default) → returns a config PREVIEW only.
              NEVER executes anything. Show the preview to the user and ask them
              to confirm before proceeding.
      Step 2: Call again with confirmed=True ONLY after the user says yes.

    After executing: remind user to call config_save + config_deploy (or
    recalculate_and_deploy) to push the policy to the device. NDFC may overwrite
    freeform config on a future recalculate.

    Args:
        fabric_name:   Fabric the switch belongs to
        serial_number: Switch serial number
        config_text:   Raw NX-OS configuration block
        description:   Optional label shown in NDFC UI
        confirmed:     False (default) = preview only. True = execute.
    """
    if not confirmed:
        line_count = len([l for l in config_text.splitlines() if l.strip()])
        result = {
            "status":       "confirmation_required",
            "fabric_name":  fabric_name,
            "serial_number": serial_number,
            "description":  description or "Freeform via MCP",
            "line_count":   line_count,
            "config_preview": config_text,
            "warning": (
                "⚠️  FREEFORM CONFIG — this creates a switch_freeform policy in NDFC. "
                "It bypasses the NDFC intent model. NDFC may overwrite or flag this config "
                "as out-of-sync during a future recalculate/redeploy. "
                "Proceed only if no standard NDFC API covers this requirement."
            ),
            "next_step": (
                "Show the config_preview to the user. "
                "Ask: 'Do you want to apply this freeform config to this switch? (yes/no)'. "
                "If user confirms, call apply_freeform again with confirmed=True. "
                "If user declines, abort."
            ),
        }
        log_result("apply_freeform[preview]", result)
        return result

    # confirmed=True — execute
    body = {
        "fabricName":          fabric_name,
        "serialNumber":        serial_number,
        "entityType":          "SWITCH",
        "entityName":          serial_number,
        "templateName":        "switch_freeform",
        "templateContentType": "PYTHON",
        "nvPairs":             {"CONF": config_text},
        "description":         description or "Freeform config via MCP",
        "policyId":            "",
        "priority":            500,
    }
    result = await apost("/lan-fabric/rest/control/policies", body=body,
                  tool_name="apply_freeform[execute]")
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":   "applied",
            "reminder": (
                "Freeform policy created in NDFC. "
                "Run config_save + config_deploy (or recalculate_and_deploy) "
                "to push it to the switch. "
                "Note: this config may be overwritten if NDFC recalculates the fabric."
            ),
        })
    log_result("apply_freeform[execute]", result)
    return result


@mcp.tool()
async def config_save(fabric_name: str) -> dict:
    """
    Save fabric configuration to the NDFC staging area.
    Always run this before config_deploy to ensure pending changes are captured.

    Args:
        fabric_name: Fabric name
    """
    result = await apost(
        f"/lan-fabric/rest/control/fabrics/{fabric_name}/config-save",
        body={}, tool_name="config_save",
    )
    log_result("config_save", result)
    return result


@mcp.tool()
async def config_deploy(fabric_name: str, serial_numbers: list[str] = None) -> dict:
    """
    Deploy staged configuration to devices.
    Optionally target specific switches; omit to deploy all pending changes.

    Args:
        fabric_name:    Fabric name
        serial_numbers: Optional list of switch serial numbers to target
    """
    body: dict = {"forceShowRun": False, "inclAllMSDSwitches": False}
    if serial_numbers:
        body["serialNumbers"] = serial_numbers
    result = await apost(
        f"/lan-fabric/rest/control/fabrics/{fabric_name}/config-deploy",
        body=body, tool_name="config_deploy",
    )
    log_result("config_deploy", result)
    return result


@mcp.tool()
async def deploy_config(fabric_name: str, serial_numbers: list[str] = None) -> dict:
    """
    Alias for config_deploy — deploy staged configuration to devices.

    Args:
        fabric_name:    Fabric name
        serial_numbers: Optional list of switch serial numbers to target
    """
    return await config_deploy(fabric_name, serial_numbers)


@mcp.tool()
async def recalculate_and_deploy(fabric_name: str) -> dict:
    """
    Full recalculate + deploy in one shot.
    Runs config_save followed immediately by config_deploy for the entire fabric.

    Args:
        fabric_name: Fabric name
    """
    save_result   = await config_save(fabric_name)
    deploy_result = await config_deploy(fabric_name)
    result = {
        "status":        "recalculated_and_deployed",
        "fabric":        fabric_name,
        "save_result":   save_result,
        "deploy_result": deploy_result,
    }
    log_result("recalculate_and_deploy", result)
    return result


# ──────────────────────────────────────────────────────────────────────────────
# VRFs
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def get_vrfs(fabric_name: str) -> dict:
    """
    List all VRFs in a fabric — name, VNI, VLAN, status, template, ASN.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    data = await aget(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs",
               tool_name="get_vrfs")
    if isinstance(data, list):
        result = []
        for v in data:
            cfg = {}
            try:
                cfg = json.loads(v.get("vrfTemplateConfig", "{}"))
            except Exception:
                pass
            result.append({
                "name":       v.get("vrfName"),
                "vni":        v.get("vrfId") or cfg.get("vrfSegmentId"),
                "vlan":       cfg.get("vrfVlanId"),
                "status":     v.get("vrfStatus") or v.get("status"),
                "template":   v.get("vrfTemplate"),
                "segmentId":  cfg.get("vrfSegmentId"),
            })
        return {"fabric": fabric_name, "count": len(result), "vrfs": result}
    return data


@mcp.tool()
async def get_vrf_attachments(fabric_name: str) -> dict:
    """
    Show which switches VRFs are deployed to.
    On multi-site fabrics this queries the MSD parent for complete data.

    Args:
        fabric_name: Child fabric name (e.g. 'site1') — MSD routing is automatic
    """
    write_fab = _write_fabric(fabric_name)
    data = await aget(f"/lan-fabric/rest/top-down/fabrics/{write_fab}/vrfs/attachments",
               tool_name="get_vrf_attachments")
    return {"fabric": fabric_name, "msd_fabric": write_fab, "attachments": data}


@mcp.tool()
async def create_vrf(
    fabric_name: str,
    vrf_name: str,
    description: str = "",
    vrf_id: int = None,
    vlan_id: int = None,
) -> dict:
    """
    Create a new VRF using Default_VRF_Universal template.
    Auto-assigns L3 VNI (50001+) and VLAN ID (3001+) if not provided.
    On multi-site fabrics the MSD parent is used automatically.
    This is step 1 of 3 — follow with attach_vrf then deploy_vrf.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
        vrf_name:    VRF name — alphanumeric, underscores and hyphens only
        description: Optional description
        vrf_id:      Optional L3 VNI / segment ID (auto-assigned if omitted)
        vlan_id:     Optional VLAN ID (auto-assigned if omitted)
    """
    write_fab = _write_fabric(fabric_name)

    # Auto-assign IDs by inspecting existing VRFs on the write fabric
    existing = await aget(f"/lan-fabric/rest/top-down/fabrics/{write_fab}/vrfs",
                   tool_name="create_vrf[get_existing]")
    used_ids, used_vlans = set(), set()
    if isinstance(existing, list):
        for v in existing:
            cfg_str = v.get("vrfTemplateConfig", "{}")
            try:
                cfg = json.loads(cfg_str) if isinstance(cfg_str, str) else cfg_str
                used_vlans.add(int(cfg.get("vrfVlanId",    0)))
                used_ids.add(  int(cfg.get("vrfSegmentId", 0)))
            except Exception:
                pass

    seg_id = int(vrf_id)  if vrf_id  else next(i for i in range(50001, 59000) if i not in used_ids)
    vlan   = int(vlan_id) if vlan_id else next(i for i in range(3001,  3999)  if i not in used_vlans)

    body = {
        "fabric":               write_fab,
        "vrfName":              vrf_name,
        "vrfTemplate":          "Default_VRF_Universal",
        "vrfExtensionTemplate": "Default_VRF_Extension_Universal",
        "vrfTemplateConfig":    _build_vrf_template_config(vrf_name, seg_id, vlan, description),
        "vrfId":                seg_id,
        "hierarchicalKey":      write_fab,
        "serviceVrfTemplate":   None,
    }

    result = await apost(
        f"/lan-fabric/rest/top-down/fabrics/{write_fab}/vrfs",
        body=body, tool_name="create_vrf",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":     "created",
            "vrfName":    vrf_name,
            "fabric":     fabric_name,
            "msd_fabric": write_fab,
            "segmentId":  seg_id,
            "vlanId":     vlan,
            "next_step":  f"Now call attach_vrf(fabric_name='{fabric_name}', vrf_name='{vrf_name}')",
        })
    log_result("create_vrf", result)
    return result


@mcp.tool()
async def attach_vrf(
    fabric_name: str,
    vrf_name: str,
    serial_numbers: list[str] = None,
) -> dict:
    """
    Attach a VRF to switches in a fabric.
    Step 2 of 3 — run after create_vrf, before deploy_vrf.
    If serial_numbers is empty or omitted, attaches to ALL leaf switches automatically.
    On multi-site fabrics the POST goes to the MSD parent automatically.

    Args:
        fabric_name:    Fabric name (e.g. 'site1')
        vrf_name:       VRF name to attach
        serial_numbers: Switch serial numbers. Leave empty to attach to all leafs.
    """
    write_fab = _write_fabric(fabric_name)

    # Look up the VRF VLAN ID from the write fabric
    vlan_id = 0
    try:
        vrfs = await aget(f"/lan-fabric/rest/top-down/fabrics/{write_fab}/vrfs",
                   tool_name="attach_vrf[lookup_vlan]")
        for v in (vrfs if isinstance(vrfs, list) else []):
            if v.get("vrfName") == vrf_name:
                cfg = json.loads(v.get("vrfTemplateConfig", "{}"))
                vlan_id = int(cfg.get("vrfVlanId", 0))
                break
    except Exception:
        pass

    # Auto-discover leaf switches if none provided
    serials = list(serial_numbers) if serial_numbers else []
    if not serials:
        serials = _get_leaf_serials(fabric_name)
        if not serials:
            return {
                "error": (f"No leaf switches found in fabric '{fabric_name}' — "
                          "provide serial_numbers manually.")
            }

    # fabric in each lanAttachList item = child site fabric (not MSD)
    lan_attach_list = [
        {
            "fabric": fabric_name, "vrfName": vrf_name,
            "serialNumber": s, "vlan": vlan_id, "freeformConfig": "",
            "deployment": True, "extensionValues": "", "instanceValues": "",
            "isAttached": True,
        }
        for s in serials if s
    ]

    result = await apost(
        f"/lan-fabric/rest/top-down/fabrics/{write_fab}/vrfs/attachments",
        body=[{"vrfName": vrf_name, "lanAttachList": lan_attach_list}],
        tool_name="attach_vrf",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":    "attached",
            "vrfName":   vrf_name,
            "fabric":    fabric_name,
            "msd_fabric": write_fab,
            "vlanId":    vlan_id,
            "switches":  serials,
            "next_step": f"Now call deploy_vrf(fabric_name='{fabric_name}', vrf_name='{vrf_name}')",
        })
    log_result("attach_vrf", result)
    return result


@mcp.tool()
async def deploy_vrf(fabric_name: str, vrf_name: str) -> dict:
    """
    Deploy a VRF to all attached switches — pushes config live to devices.
    Step 3 of 3 — run after attach_vrf.
    Includes a 15-second async wait after deploy to avoid race conditions on delete.

    Args:
        fabric_name: Fabric name
        vrf_name:    VRF name to deploy
    """
    write_fab = _write_fabric(fabric_name)
    # vrfNames must be a comma-string, not a list
    names_str = ",".join(vrf_name) if isinstance(vrf_name, list) else vrf_name
    result    = await apost(
        f"/lan-fabric/rest/top-down/fabrics/{write_fab}/vrfs/deployments",
        body={"vrfNames": names_str}, tool_name="deploy_vrf",
    )
    await asyncio.sleep(15)   # non-blocking wait — allows NDFC to process before any delete
    if isinstance(result, dict) and "error" not in result:
        result.update({"status": "deployed", "vrfName": vrf_name, "fabric": fabric_name})
    log_result("deploy_vrf", result)
    return result


@mcp.tool()
async def detach_vrf(
    fabric_name: str,
    vrf_name: str,
    serial_numbers: list[str],
) -> dict:
    """
    Detach a VRF from specific switches (isAttached=False).
    Follow with deploy_vrf to push the removal, then delete_vrf to remove the object.
    On multi-site fabrics the POST goes to the MSD parent automatically.

    Args:
        fabric_name:    Fabric name (e.g. 'site1')
        vrf_name:       VRF name to detach
        serial_numbers: List of switch serial numbers to detach from (required)
    """
    write_fab = _write_fabric(fabric_name)

    lan_attach_list = [
        {
            "fabric": fabric_name, "vrfName": vrf_name,
            "serialNumber": s, "vlan": 0, "freeformConfig": "",
            "deployment": False, "extensionValues": "", "instanceValues": "",
            "isAttached": False,
        }
        for s in serial_numbers if s
    ]

    result = await apost(
        f"/lan-fabric/rest/top-down/fabrics/{write_fab}/vrfs/attachments",
        body=[{"vrfName": vrf_name, "lanAttachList": lan_attach_list}],
        tool_name="detach_vrf",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":    "detached",
            "vrfName":   vrf_name,
            "fabric":    fabric_name,
            "switches":  serial_numbers,
            "next_step": (f"Run deploy_vrf(fabric_name='{fabric_name}', vrf_name='{vrf_name}') "
                          "to push the removal, then delete_vrf to remove the VRF object."),
        })
    log_result("detach_vrf", result)
    return result


@mcp.tool()
async def delete_vrf(fabric_name: str, vrf_name: str) -> dict:
    """
    Delete a VRF object from NDFC.
    The VRF MUST be fully detached and deployed (removal pushed) first.
    On multi-site fabrics the DELETE goes to the MSD parent automatically.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
        vrf_name:    VRF name to delete
    """
    write_fab = _write_fabric(fabric_name)
    result    = await adelete(
        f"/lan-fabric/rest/top-down/fabrics/{write_fab}/vrfs/{vrf_name}",
        tool_name="delete_vrf",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({"status": "deleted", "vrfName": vrf_name,
                        "fabric": fabric_name, "msd_fabric": write_fab})
    log_result("delete_vrf", result)
    return result


# ──────────────────────────────────────────────────────────────────────────────
# NETWORKS
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def get_networks(fabric_name: str) -> dict:
    """
    List all overlay networks — VLAN, VNI, VRF, anycast gateway, L2/L3, status.

    Args:
        fabric_name: Fabric name
    """
    data = await aget(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks",
               tool_name="get_networks")
    if isinstance(data, list):
        result = []
        for n in data:
            cfg = {}
            try:
                cfg = json.loads(n.get("networkTemplateConfig", "{}"))
            except Exception:
                pass
            result.append({
                "name":     n.get("networkName"),
                "vni":      n.get("networkId") or cfg.get("vni") or cfg.get("segmentId"),
                "vlan":     cfg.get("vlanId"),
                "vrf":      n.get("vrf") or cfg.get("vrfName"),
                "gateway":  cfg.get("gatewayIpAddress"),
                "l2_only":  cfg.get("isLayer2Only") == "true",
                "status":   n.get("networkStatus") or n.get("status"),
                "template": n.get("networkTemplate"),
            })
        return {"fabric": fabric_name, "count": len(result), "networks": result}
    return data


@mcp.tool()
async def get_network_attachments(fabric_name: str) -> dict:
    """
    Show which leaf switches each network is deployed to.
    On multi-site fabrics this queries the MSD parent for complete data.

    Args:
        fabric_name: Child fabric name (e.g. 'site1') — MSD routing is automatic
    """
    write_fab = _write_fabric(fabric_name)
    data = await aget(f"/lan-fabric/rest/top-down/fabrics/{write_fab}/networks/attachments",
               tool_name="get_network_attachments")
    return {"fabric": fabric_name, "msd_fabric": write_fab, "attachments": data}


@mcp.tool()
async def create_network(
    fabric_name: str,
    network_name: str,
    vrf_name: str = "",
    gateway_ip: str = "",
    is_layer2: bool = False,
    vlan_id: int = None,
    vni: int = None,
    description: str = "",
) -> dict:
    """
    Create a new overlay network using Default_Network_Universal.
    Auto-assigns VLAN (100+) and L2 VNI (30001+) if not provided.
    On multi-site fabrics the MSD parent is used automatically.
    This is step 1 of 3 — follow with attach_network then deploy_network.

    Args:
        fabric_name:  Fabric name (e.g. 'site1')
        network_name: Network name — alphanumeric, underscores and hyphens only
        vrf_name:     VRF this network belongs to (required for L3)
        gateway_ip:   Anycast gateway IP/prefix e.g. '10.1.100.1/24' (L3 only)
        is_layer2:    True for L2-only network (no IP gateway)
        vlan_id:      Optional VLAN ID (auto-assigned if omitted)
        vni:          Optional L2 VNI (auto-assigned if omitted)
        description:  Optional description
    """
    write_fab = _write_fabric(fabric_name)

    # Auto-assign IDs by inspecting existing networks on the write fabric
    existing = await aget(f"/lan-fabric/rest/top-down/fabrics/{write_fab}/networks",
                   tool_name="create_network[get_existing]")
    used_vlans, used_vnis = set(), set()
    if isinstance(existing, list):
        for n in existing:
            cfg_str = n.get("networkTemplateConfig", "{}")
            try:
                cfg = json.loads(cfg_str) if isinstance(cfg_str, str) else cfg_str
                used_vlans.add(int(cfg.get("vlanId", 0)))
                used_vnis.add( int(cfg.get("segmentId", cfg.get("vni", 0))))
            except Exception:
                pass

    vlan = vlan_id or next(i for i in range(100,   4000)  if i not in used_vlans)
    v    = vni     or next(i for i in range(30001, 39000) if i not in used_vnis)
    gw   = gateway_ip if (gateway_ip and not is_layer2) else ""

    body = {
        "fabric":                   write_fab,
        "networkName":              network_name,
        "displayName":              network_name,
        "networkId":                v,
        "networkTemplate":          "Default_Network_Universal",
        "networkExtensionTemplate": "Default_Network_Extension_Universal",
        "networkTemplateConfig":    _build_network_template_config(
                                        vlan, v, gw, description, is_layer2),
        "vrf":                      vrf_name if not is_layer2 else "",
    }

    result = await apost(
        f"/lan-fabric/rest/top-down/fabrics/{write_fab}/networks",
        body=body, tool_name="create_network",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":      "created",
            "networkName": network_name,
            "fabric":      fabric_name,
            "msd_fabric":  write_fab,
            "vlanId":      vlan,
            "vni":         v,
            "gateway":     gw,
            "vrf":         vrf_name,
            "next_step":   f"Now call attach_network(fabric_name='{fabric_name}', network_name='{network_name}')",
        })
    log_result("create_network", result)
    return result


@mcp.tool()
async def attach_network(
    fabric_name: str,
    network_name: str,
    serial_numbers: list[str] = None,
) -> dict:
    """
    Attach a network to leaf switches in a fabric.
    Step 2 of 3 — run after create_network, before deploy_network.
    If serial_numbers is empty or omitted, attaches to ALL leaf switches automatically.
    On multi-site fabrics the POST goes to the MSD parent automatically.

    Args:
        fabric_name:    Fabric name (e.g. 'site1')
        network_name:   Network name to attach
        serial_numbers: Switch serial numbers. Leave empty to attach to all leafs.
    """
    write_fab = _write_fabric(fabric_name)

    # Look up the network VLAN ID from the write fabric
    vlan_id = 0
    try:
        nets = await aget(f"/lan-fabric/rest/top-down/fabrics/{write_fab}/networks",
                   tool_name="attach_network[lookup_vlan]")
        for n in (nets if isinstance(nets, list) else []):
            if n.get("networkName") == network_name:
                cfg = json.loads(n.get("networkTemplateConfig", "{}"))
                vlan_id = int(cfg.get("vlanId", 0))
                break
    except Exception:
        pass

    # Auto-discover leaf switches if none provided
    serials = list(serial_numbers) if serial_numbers else []
    if not serials:
        serials = _get_leaf_serials(fabric_name)
        if not serials:
            return {
                "error": (f"No leaf switches found in fabric '{fabric_name}' — "
                          "provide serial_numbers manually.")
            }

    # fabric in each lanAttachList item = child site fabric (not MSD)
    lan_attach_list = [
        {
            "fabric":         fabric_name,
            "networkName":    network_name,
            "serialNumber":   s,
            "vlan":           vlan_id,
            "dot1QVlan":      vlan_id,
            "freeformConfig": "",
            "deployment":     True,
            "extensionValues": "",
            "instanceValues":  "",
            "isAttached":     True,
        }
        for s in serials if s
    ]

    result = await apost(
        f"/lan-fabric/rest/top-down/fabrics/{write_fab}/networks/attachments",
        body=[{"networkName": network_name, "lanAttachList": lan_attach_list}],
        tool_name="attach_network",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":      "attached",
            "networkName": network_name,
            "fabric":      fabric_name,
            "msd_fabric":  write_fab,
            "vlanId":      vlan_id,
            "switches":    serials,
            "next_step":   (f"Now call deploy_network(fabric_name='{fabric_name}', "
                            f"network_names=['{network_name}'])"),
        })
    log_result("attach_network", result)
    return result


@mcp.tool()
async def deploy_network(fabric_name: str, network_names: list[str]) -> dict:
    """
    Push network config to devices and make it live.
    Step 3 of 3 — run after attach_network.
    Includes a 15-second async wait after deploy to avoid race conditions on delete.
    Pass multiple names to deploy several networks in a single call.

    Args:
        fabric_name:   Fabric name
        network_names: List of network names to deploy (e.g. ['NET_A', 'NET_B'])
    """
    write_fab = _write_fabric(fabric_name)
    names_str = ",".join(network_names) if isinstance(network_names, list) else network_names
    result    = await apost(
        f"/lan-fabric/rest/top-down/fabrics/{write_fab}/networks/deployments",
        body={"networkNames": names_str}, tool_name="deploy_network",
    )
    await asyncio.sleep(15)   # non-blocking wait — allows NDFC to process before any delete
    if isinstance(result, dict) and "error" not in result:
        result.update({"status": "deployed", "networkNames": network_names,
                        "fabric": fabric_name, "msd_fabric": write_fab})
    log_result("deploy_network", result)
    return result


@mcp.tool()
async def detach_network(
    fabric_name: str,
    network_name: str,
    serial_numbers: list[str],
) -> dict:
    """
    Detach a network from specific switches (isAttached=False).
    Follow with deploy_network to push the removal, then delete_network.
    On multi-site fabrics the POST goes to the MSD parent automatically.

    Args:
        fabric_name:    Fabric name (e.g. 'site1')
        network_name:   Network name to detach
        serial_numbers: List of switch serial numbers to detach from (required)
    """
    write_fab = _write_fabric(fabric_name)

    # Look up VLAN ID
    vlan_id = 0
    try:
        nets = await aget(f"/lan-fabric/rest/top-down/fabrics/{write_fab}/networks",
                   tool_name="detach_network[lookup_vlan]")
        for n in (nets if isinstance(nets, list) else []):
            if n.get("networkName") == network_name:
                cfg = json.loads(n.get("networkTemplateConfig", "{}"))
                vlan_id = int(cfg.get("vlanId", 0))
                break
    except Exception:
        pass

    lan_attach_list = [
        {
            "fabric":         fabric_name,
            "networkName":    network_name,
            "serialNumber":   s,
            "vlan":           vlan_id,
            "freeformConfig": "",
            "deployment":     False,
            "extensionValues": "",
            "instanceValues":  "",
            "isAttached":     False,
        }
        for s in serial_numbers if s
    ]

    result = await apost(
        f"/lan-fabric/rest/top-down/fabrics/{write_fab}/networks/attachments",
        body=[{"networkName": network_name, "lanAttachList": lan_attach_list}],
        tool_name="detach_network",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":      "detached",
            "networkName": network_name,
            "fabric":      fabric_name,
            "vlanId":      vlan_id,
            "switches":    serial_numbers,
            "next_step":   (f"Run deploy_network(fabric_name='{fabric_name}', "
                            f"network_names=['{network_name}']) to push removal, "
                            "then delete_network to remove the object."),
        })
    log_result("detach_network", result)
    return result


@mcp.tool()
async def delete_network(fabric_name: str, network_name: str) -> dict:
    """
    Delete a network object from NDFC.
    The network MUST be fully detached and deployed (removal pushed) first.
    On multi-site fabrics the DELETE goes to the MSD parent automatically.

    Args:
        fabric_name:  Fabric name (e.g. 'site1')
        network_name: Network name to delete
    """
    write_fab = _write_fabric(fabric_name)
    result    = await adelete(
        f"/lan-fabric/rest/top-down/fabrics/{write_fab}/networks/{network_name}",
        tool_name="delete_network",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({"status": "deleted", "networkName": network_name,
                        "fabric": fabric_name, "msd_fabric": write_fab})
    log_result("delete_network", result)
    return result


# ──────────────────────────────────────────────────────────────────────────────
# NX-API / SSH — LIVE SWITCH DATA
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def exec_nxapi(switch_ip: str, command: str,
                     cmd_type: str = "cli_show_ascii") -> dict:
    """
    Run any NX-OS command directly on a switch via NX-API.
    Tries HTTPS first, HTTP fallback. For config commands (conf t / configure)
    uses JSON-RPC automatically. Falls back to NDFC proxy for running-config,
    interface status, and inventory data when direct access is blocked.

    Requires SWITCH_PASSWORD (or NDFC_PASSWORD) in .env.
    If auth fails (401), update SWITCH_USERNAME / SWITCH_PASSWORD in .env.
    Use switch NX-API IPs (10.211.211.x) — NOT the NDFC management range.

    Common show commands:
      show version                          show ip arp vrf <VRF>
      show bgp l2vpn evpn summary           show nve peers
      show vxlan                            show interface status
      show ip interface brief vrf <VRF>     show ip route vrf <VRF>
      show mac address-table                show processes cpu | head 15
      show system resources                 show lldp neighbors
      show running-config

    Args:
        switch_ip: Switch NX-API IP (e.g. '10.211.211.11' — NOT 10.212.212.x)
        command:   NX-OS CLI command
        cmd_type:  'cli_show_ascii' (default) or 'cli_show' or 'cli_conf'
    """
    loop   = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        _executor, lambda: _nxapi_smart(switch_ip, command, cmd_type)
    )
    log_result("exec_nxapi", result)
    return result


@mcp.tool()
async def exec_nxapi_bulk(switch_ips: list[str], command: str,
                          cmd_type: str = "cli_show_ascii") -> dict:
    """
    Run the same NX-OS command on multiple switches IN PARALLEL.
    Each switch uses the smart NX-API path (direct → NDFC fallback).
    Use switch NX-API IPs (10.211.211.x) — NOT the NDFC management range.

    Args:
        switch_ips: List of switch NX-API IPs (e.g. ['10.211.211.11','10.211.211.13'])
        command:    NX-OS CLI command to run on all switches
        cmd_type:   'cli_show_ascii' (default) or 'cli_show'
    """
    log.info("─" * 50)
    log.info(">> TOOL    : exec_nxapi_bulk  switches=%d  cmd=%s",
             len(switch_ips), command)
    loop = asyncio.get_event_loop()
    # Run all switches concurrently in the thread pool — avoids sequential blocking
    tasks = [
        loop.run_in_executor(_executor, lambda ip=ip: _nxapi_smart(ip, command, cmd_type))
        for ip in switch_ips
    ]
    results = list(await asyncio.gather(*tasks))
    summary = {
        "command":  command,
        "total":    len(switch_ips),
        "success":  sum(1 for r in results if "error" not in r),
        "failed":   sum(1 for r in results if "error"     in r),
        "results":  results,
    }
    log_result("exec_nxapi_bulk", summary)
    return summary


@mcp.tool()
async def exec_ssh(host: str, command: str,
                   username: str = None, password: str = None,
                   port: int = 22) -> dict:
    """
    Execute a CLI command on a switch via SSH and return the output.
    Uses SWITCH_USERNAME / SWITCH_PASSWORD from .env by default.
    Requires the 'paramiko' package (pip install paramiko).

    Args:
        host:     Switch hostname or IP
        command:  CLI command to run
        username: Override username (optional — falls back to SWITCH_USERNAME)
        password: Override password (optional — falls back to SWITCH_PASSWORD)
        port:     SSH port (default 22)
    """
    log.info("─" * 50)
    log.info(">> TOOL    : exec_ssh  host=%s  cmd=%s", host, command)
    sw_user, sw_pass = _sw_creds()
    u = username or sw_user
    p = password or sw_pass

    def _do_ssh():
        try:
            import paramiko
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(host, port=port, username=u, password=p,
                           timeout=15, look_for_keys=False, allow_agent=False)
            _, stdout, stderr = client.exec_command(command, timeout=30)
            out  = stdout.read().decode("utf-8", errors="replace")
            err  = stderr.read().decode("utf-8", errors="replace")
            exit_status = stdout.channel.recv_exit_status()
            client.close()
            return {
                "host":      host,
                "command":   command,
                "output":    out[:4000],
                "stderr":    err[:500] if err.strip() else "",
                "exit_code": exit_status,
            }
        except ImportError:
            return {"error": "paramiko not installed — run: pip install paramiko",
                    "host": host, "command": command}
        except Exception as exc:
            return {"error": str(exc), "host": host, "command": command}

    loop   = asyncio.get_event_loop()
    result = await loop.run_in_executor(_executor, _do_ssh)
    log_result("exec_ssh", result)
    return result


# ──────────────────────────────────────────────────────────────────────────────
# TOPOLOGY & ALARMS
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def get_topology(fabric_name: str) -> dict:
    """
    Spine-leaf topology — switches (nodes) + inter-switch links (edges).

    Args:
        fabric_name: Fabric name
    """
    # /fabrics/{fabric}/switches returns 405 on this NDFC version —
    # use the inventory endpoint which is confirmed working
    switches = await aget("/lan-fabric/rest/inventory/switches",
                   params={"fabricName": fabric_name},
                   tool_name="get_topology[switches]")
    links    = await aget("/lan-fabric/rest/control/links",
                   params={"fabricName": fabric_name},
                   tool_name="get_topology[links]")
    return {
        "fabric":   fabric_name,
        "switches": switches if isinstance(switches, list) else [],
        "links":    links    if isinstance(links,    list) else [],
    }


@mcp.tool()
async def get_alarms(fabric_name: str = "", severity: str = "") -> dict:
    """
    Active anomalies and alarms with severity.

    Args:
        fabric_name: Filter by fabric name (optional)
        severity:    critical | major | minor | warning (optional)
    """
    params = {}
    if fabric_name: params["fabricName"] = fabric_name
    if severity:    params["severity"]   = severity
    return wrap(await aget("/anomalies/details", base=BASE_ANALYZE,
                    params=params, tool_name="get_alarms"), key="alarms")


@mcp.tool()
async def get_events(fabric_name: str = "") -> dict:
    """
    Fabric audit log / event records.

    Args:
        fabric_name: Filter by fabric name (optional)
    """
    if fabric_name:
        data = await aget(f"/lan-fabric/rest/control/fabrics/{fabric_name}/events",
                   tool_name="get_events")
    else:
        data = await aget("/fm/events", tool_name="get_events")
    return wrap(data, key="events")


# ──────────────────────────────────────────────────────────────────────────────
# TROUBLESHOOT
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def get_fabric_health() -> dict:
    """
    Overall fabric health dashboard — switch count, VRF/network totals,
    per-switch CPU, memory, health score, status, uptime.
    Covers all fabrics and all switches in the NDFC instance.
    """
    log.info("─" * 50)
    log.info(">> TOOL    : get_fabric_health")

    try:
        switches_raw = await aget("/lan-fabric/rest/inventory/switches",
                           tool_name="get_fabric_health[switches]")
        fabrics_raw  = await aget("/lan-fabric/rest/control/fabrics",
                           tool_name="get_fabric_health[fabrics]")
    except Exception as exc:
        return {"error": str(exc)}

    switch_list = switches_raw if isinstance(switches_raw, list) else []
    fabric_list = fabrics_raw  if isinstance(fabrics_raw,  list) else []
    fabric_names = [f.get("fabricName", "") for f in fabric_list if f.get("fabricName")]

    total_vrfs = total_nets = total_ifaces = ifaces_up = 0
    for fname in fabric_names:
        try:
            vrfs = await aget(f"/lan-fabric/rest/top-down/fabrics/{fname}/vrfs",
                       tool_name="get_fabric_health[vrfs]")
            nets = await aget(f"/lan-fabric/rest/top-down/fabrics/{fname}/networks",
                       tool_name="get_fabric_health[nets]")
            total_vrfs += len(vrfs) if isinstance(vrfs, list) else 0
            total_nets += len(nets) if isinstance(nets, list) else 0
        except Exception:
            pass
        try:
            ifaces = await aget("/lan-fabric/rest/interface",
                         params={"fabricName": fname},
                         tool_name="get_fabric_health[ifaces]")
            if isinstance(ifaces, list):
                for pg in ifaces:
                    ifs = pg.get("interfaces", [])
                    total_ifaces += len(ifs)
                    for i in ifs:
                        if i.get("nvPairs", {}).get("ADMIN_STATE", "true") == "true":
                            ifaces_up += 1
        except Exception:
            pass

    switch_summary = [
        {
            "name":   s.get("logicalName", "?"),
            "ip":     s.get("ipAddress",   "?"),
            "model":  s.get("model",        "?"),
            "role":   s.get("switchRole",   "?"),
            "fabric": s.get("fabricName",   "?"),
            "status": s.get("operStatus") or s.get("status", "?"),
            "cpu":    s.get("cpuUsage",    0),
            "mem":    s.get("memoryUsage", 0),
            "health": s.get("health",      0),
            "uptime": s.get("upTimeStr",   "?"),
            "serial": s.get("serialNumber","?"),
            "ports":  s.get("numberOfPorts", 0),
        }
        for s in switch_list
    ]

    result = {
        "switch_count":    len(switch_summary),
        "switches_ok":     sum(1 for s in switch_summary if s["status"] == "ok"),
        "fabric_count":    len(fabric_names),
        "vrf_count":       total_vrfs,
        "network_count":   total_nets,
        "interface_count": total_ifaces,
        "interfaces_up":   ifaces_up,
        "switches":        switch_summary,
    }
    log_result("get_fabric_health", result)
    return result


@mcp.tool()
async def troubleshoot_wizard(
    fabric_name: str,
    network_name: str,
    vrf_name: str = "default",
    host_ip: str = "",
) -> dict:
    """
    7-step holistic troubleshooting wizard for host reachability in a network.

    Step 1 — Network deployed?     NDFC: checks networkStatus
    Step 2 — Network attachments?  NDFC: checks lanAttachList deployment status
    Step 3 — NVE/VXLAN state       NX-API: 'show nve peers' on up to 4 leafs
    Step 4 — IP interface status   NX-API: 'show ip interface brief vrf <vrf>'
    Step 5 — ARP table             NX-API: 'show ip arp vrf <vrf>' (checks host_ip)
    Step 6 — Route table           NX-API: 'show ip route [<host_ip>] vrf <vrf>'
    Step 7 — BGP EVPN summary      NX-API: 'show bgp l2vpn evpn summary'

    Args:
        fabric_name:  Fabric name (e.g. 'site1')
        network_name: Network/VLAN name to troubleshoot (e.g. 'PROD_NET_100')
        vrf_name:     VRF for ARP/route checks (default: 'default')
        host_ip:      Optional host IP to look for in ARP table
    """
    log.info("─" * 50)
    log.info(">> TOOL    : troubleshoot_wizard  fabric=%s  net=%s  vrf=%s  host=%s",
             fabric_name, network_name, vrf_name, host_ip or "n/a")

    steps = []

    def step(name: str, status: str, detail):
        steps.append({"step": name, "status": status, "detail": detail})
        log.info("   STEP    : %-30s → %s", name, status.upper())

    # Step 1 — Network deployed?
    try:
        nets = await aget(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks",
                   tool_name="troubleshoot[1_network_status]")
        net = next((n for n in (nets if isinstance(nets, list) else [])
                    if n.get("networkName") == network_name), None)
        if net:
            st = net.get("networkStatus", "unknown")
            step("Network Deployed", "ok" if st == "DEPLOYED" else "warn",
                 f"'{network_name}' status: {st}")
        else:
            step("Network Deployed", "fail",
                 f"'{network_name}' not found in fabric '{fabric_name}'")
    except Exception as e:
        step("Network Deployed", "error", str(e))

    # Step 2 — Network attachments
    try:
        write_fab   = _write_fabric(fabric_name)
        attachments = await aget(
            f"/lan-fabric/rest/top-down/fabrics/{write_fab}/networks/attachments",
            tool_name="troubleshoot[2_attachments]",
        )
        net_att = []
        for att in (attachments if isinstance(attachments, list) else []):
            if att.get("networkName") == network_name:
                for la in att.get("lanAttachList", []):
                    net_att.append({
                        "serial":   la.get("switchSerialNo", la.get("serialNumber", "?")),
                        "deployed": la.get("isLanAttached", False),
                    })
        if net_att:
            ok = sum(1 for a in net_att if a["deployed"])
            step("Network Attachments",
                 "ok" if ok == len(net_att) else "warn",
                 f"{ok}/{len(net_att)} leafs deployed: {net_att}")
        else:
            step("Network Attachments", "warn",
                 f"No attachments found for '{network_name}'")
    except Exception as e:
        step("Network Attachments", "error", str(e))

    # Collect leaf switch IPs for NX-API steps
    leaf_list = _get_leaf_list(fabric_name)
    if not leaf_list:
        log.warning("   LEAFS   : none found — NX-API steps will be skipped")

    loop = asyncio.get_event_loop()

    async def run_nxapi(switch_ip: str, command: str) -> str:
        """Run one NX-API call in the thread pool — non-blocking."""
        r = await loop.run_in_executor(
            _executor, lambda: _nxapi_smart(switch_ip, command)
        )
        if "output" in r:
            return str(r["output"])[:1200]
        return f"ERROR: {r.get('error', 'unknown')}"

    async def run_step(leafs, command_fn):
        """Run command_fn(sw) for all leafs concurrently, return name→output dict."""
        tasks = {sw["name"]: run_nxapi(sw["ip"], command_fn(sw))
                 for sw in leafs[:4]}
        results = {}
        for name, coro in tasks.items():
            results[name] = await coro
        return results

    # Step 3 — NVE/VXLAN state
    if leaf_list:
        nve = await run_step(leaf_list, lambda sw: "show nve peers")
        step("NVE/VXLAN State", "ok", nve)
    else:
        step("NVE/VXLAN State", "warn", "No leaf switches found in inventory")

    # Step 4 — IP interface status
    if leaf_list:
        intf = await run_step(leaf_list,
                              lambda sw: f"show ip interface brief vrf {vrf_name}")
        step("IP Interfaces", "ok", intf)
    else:
        step("IP Interfaces", "warn", "No leaf switches found")

    # Step 5 — ARP table
    if leaf_list:
        arp   = await run_step(leaf_list, lambda sw: f"show ip arp vrf {vrf_name}")
        found = host_ip and any(host_ip in str(v) for v in arp.values())
        detail = dict(arp)
        if host_ip:
            detail["host_check"] = (
                f"Host {host_ip} {'FOUND ✓' if found else 'NOT FOUND ✗'} in ARP tables"
            )
        step("ARP Table", "ok" if not host_ip or found else "fail", detail)
    else:
        step("ARP Table", "warn", "No leaf switches found")

    # Step 6 — Route table
    if leaf_list:
        route_cmd = (f"show ip route {host_ip} vrf {vrf_name}"
                     if host_ip else f"show ip route vrf {vrf_name}")
        routes = await run_step(leaf_list, lambda sw: route_cmd)
        step("Route Table", "ok", routes)
    else:
        step("Route Table", "warn", "No leaf switches found")

    # Step 7 — BGP EVPN summary
    if leaf_list:
        bgp = await run_step(leaf_list, lambda sw: "show bgp l2vpn evpn summary")
        step("BGP EVPN Summary", "ok", bgp)
    else:
        step("BGP EVPN Summary", "warn", "No leaf switches found")

    overall = (
        "pass" if all(s["status"] == "ok"  for s in steps) else
        "fail" if any(s["status"] == "fail" for s in steps) else
        "warn"
    )

    result = {
        "fabric":      fabric_name,
        "network":     network_name,
        "vrf":         vrf_name,
        "host_ip":     host_ip or "not checked",
        "overall":     overall,
        "steps_total": len(steps),
        "steps":       steps,
    }
    log_result("troubleshoot_wizard", result)
    return result


# ──────────────────────────────────────────────────────────────────────────────
# GENERIC
# ──────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def query_ndfc(path: str, method: str = "GET",
               api: str = "ndfc",
               body: dict = None, params: dict = None) -> dict:
    """
    Raw GET or POST to any NDFC REST endpoint.
    Use when no specific tool covers the endpoint you need.

    Args:
        path:   Full API path (e.g. '/appcenter/cisco/ndfc/api/v1/lan-fabric/rest/...')
        method: 'GET' or 'POST' (default: GET)
        api:    Base URL — 'ndfc' (default) | 'manage' | 'analyze'
        body:   JSON body for POST (optional)
        params: Query parameters (optional)
    """
    base_map = {"ndfc": BASE_NDFC, "manage": BASE_MANAGE, "analyze": BASE_ANALYZE}
    base = base_map.get(api.lower(), BASE_NDFC)
    if method.upper() == "POST":
        return wrap(await apost(path, base=base, body=body, params=params,
                         tool_name="query_ndfc"))
    return wrap(await aget(path, base=base, params=params, tool_name="query_ndfc"))


# ═══════════════════════════════════════════════════════════════════════════════
# CML TOOLS — Cisco Modeling Labs
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
async def cml_list_labs() -> dict:
    """List all CML labs with title, state, and node count."""
    raw = cml_get("/api/v0/labs?show_all=true")
    if isinstance(raw, dict) and "error" in raw:
        return raw
    lab_ids = raw if isinstance(raw, list) else []
    labs = []
    for lid in lab_ids:
        try:
            info = cml_get(f"/api/v0/labs/{lid}")
            nodes = cml_get(f"/api/v0/labs/{lid}/nodes")
            labs.append({
                "id":         lid,
                "title":      info.get("lab_title") or info.get("title", lid),
                "state":      info.get("state", "unknown"),
                "node_count": len(nodes) if isinstance(nodes, list) else 0,
                "owner":      info.get("owner", ""),
            })
        except Exception:
            labs.append({"id": lid, "title": lid, "state": "unknown"})
    return {"count": len(labs), "labs": labs}


@mcp.tool()
async def cml_get_lab(lab_id: str) -> dict:
    """
    Get details and topology of a CML lab.

    Args:
        lab_id: CML lab ID
    """
    info = cml_get(f"/api/v0/labs/{lab_id}")
    topo = cml_get(f"/api/v0/labs/{lab_id}/topology")
    return {"lab": info, "topology": topo}


@mcp.tool()
async def cml_create_lab(title: str) -> dict:
    """
    Create a new empty CML lab.

    Args:
        title: Lab title / name
    """
    result = cml_post("/api/v0/labs", {"title": title})
    lab_id = result if isinstance(result, str) else result.get("id", str(result))
    return {"created": True, "lab_id": lab_id, "title": title}


@mcp.tool()
async def cml_start_lab(lab_id: str) -> dict:
    """
    Start all nodes in a CML lab.

    Args:
        lab_id: CML lab ID
    """
    result = cml_put(f"/api/v0/labs/{lab_id}/start")
    return {"started": True, "lab_id": lab_id, "result": result}


@mcp.tool()
async def cml_stop_lab(lab_id: str) -> dict:
    """
    Stop all nodes in a CML lab.

    Args:
        lab_id: CML lab ID
    """
    result = cml_put(f"/api/v0/labs/{lab_id}/stop")
    return {"stopped": True, "lab_id": lab_id, "result": result}


@mcp.tool()
async def cml_wipe_lab(lab_id: str) -> dict:
    """
    Wipe a CML lab (clear configs and runtime state). Lab must be stopped first.

    Args:
        lab_id: CML lab ID
    """
    result = cml_put(f"/api/v0/labs/{lab_id}/wipe")
    return {"wiped": True, "lab_id": lab_id, "result": result}


@mcp.tool()
async def cml_delete_lab(lab_id: str) -> dict:
    """
    Permanently delete a CML lab and all its nodes.

    Args:
        lab_id: CML lab ID
    """
    result = cml_del(f"/api/v0/labs/{lab_id}")
    return {"deleted": True, "lab_id": lab_id, "result": result}


@mcp.tool()
async def cml_list_nodes(lab_id: str) -> dict:
    """
    List all nodes in a CML lab with state and type.

    Args:
        lab_id: CML lab ID
    """
    node_ids = cml_get(f"/api/v0/labs/{lab_id}/nodes")
    if isinstance(node_ids, dict) and "error" in node_ids:
        return node_ids
    nodes = []
    for nid in (node_ids if isinstance(node_ids, list) else []):
        try:
            n = cml_get(f"/api/v0/labs/{lab_id}/nodes/{nid}")
            nodes.append({
                "id":    nid,
                "label": n.get("label", nid),
                "type":  n.get("node_definition", ""),
                "state": n.get("state", "unknown"),
                "cpu":   n.get("cpus", 1),
                "ram":   n.get("ram", 0),
            })
        except Exception:
            nodes.append({"id": nid})
    return {"lab_id": lab_id, "count": len(nodes), "nodes": nodes}


@mcp.tool()
async def cml_add_node(
    lab_id: str,
    label: str,
    node_def: str,
    x: int = 0,
    y: int = 0,
    config: str = "",
) -> dict:
    """
    Add a node to a CML lab.

    node_def options: nxosv9000 | iosv | iosvl2 | ubuntu | alpine | server

    Args:
        lab_id:   CML lab ID
        label:    Node display name
        node_def: Node type / definition ID
        x:        Canvas X coordinate (optional)
        y:        Canvas Y coordinate (optional)
        config:   Initial node configuration (optional)
    """
    result = cml_post(f"/api/v0/labs/{lab_id}/nodes", {
        "label":           label,
        "node_definition": node_def,
        "x":               x,
        "y":               y,
        "configuration":   config,
    })
    node_id = result if isinstance(result, str) else result.get("id", str(result))
    return {"added": True, "node_id": node_id, "label": label, "node_def": node_def}


@mcp.tool()
async def cml_add_link(
    lab_id: str,
    src_node: str,
    dst_node: str,
    src_slot: int = 0,
    dst_slot: int = 0,
) -> dict:
    """
    Connect two nodes in a CML lab via their interface slots.

    Args:
        lab_id:    CML lab ID
        src_node:  Source node ID
        dst_node:  Destination node ID
        src_slot:  Source interface slot (default 0)
        dst_slot:  Destination interface slot (default 0)
    """
    src_if = cml_post(f"/api/v0/labs/{lab_id}/interfaces",
                      {"node": src_node, "slot": src_slot})
    dst_if = cml_post(f"/api/v0/labs/{lab_id}/interfaces",
                      {"node": dst_node, "slot": dst_slot})
    if isinstance(src_if, dict) and "error" in src_if:
        return src_if
    if isinstance(dst_if, dict) and "error" in dst_if:
        return dst_if

    src_id = src_if if isinstance(src_if, str) else src_if.get("id", "")
    dst_id = dst_if if isinstance(dst_if, str) else dst_if.get("id", "")

    result  = cml_post(f"/api/v0/labs/{lab_id}/links",
                       {"src_int": src_id, "dst_int": dst_id})
    link_id = result if isinstance(result, str) else result.get("id", str(result))
    return {"linked": True, "link_id": link_id,
            "src_node": src_node, "dst_node": dst_node}


@mcp.tool()
async def cml_node_console(lab_id: str, node_id: str) -> dict:
    """
    Get the console log from a CML node (last 2000 characters).

    Args:
        lab_id:  CML lab ID
        node_id: Node ID
    """
    result = cml_get(f"/api/v0/labs/{lab_id}/nodes/{node_id}/console_log")
    log_str = result if isinstance(result, str) else json.dumps(result)
    return {"lab_id": lab_id, "node_id": node_id, "console": log_str[-2000:]}


@mcp.tool()
async def cml_start_node(lab_id: str, node_id: str) -> dict:
    """
    Start a specific node in a CML lab.

    Args:
        lab_id:  CML lab ID
        node_id: Node ID
    """
    result = cml_put(f"/api/v0/labs/{lab_id}/nodes/{node_id}/state/start")
    return {"started": True, "lab_id": lab_id, "node_id": node_id, "result": result}


@mcp.tool()
async def cml_stop_node(lab_id: str, node_id: str) -> dict:
    """
    Stop a specific node in a CML lab.

    Args:
        lab_id:  CML lab ID
        node_id: Node ID
    """
    result = cml_put(f"/api/v0/labs/{lab_id}/nodes/{node_id}/state/stop")
    return {"stopped": True, "lab_id": lab_id, "node_id": node_id, "result": result}


@mcp.tool()
async def cml_node_definitions() -> dict:
    """
    List all available CML node type definitions.
    Returns id and description for each available node type
    (NX-OS, IOS, IOS-XE, Ubuntu, Alpine, server, etc.).
    """
    defs = cml_get("/api/v0/node_definitions")
    if isinstance(defs, list):
        return {
            "count": len(defs),
            "node_definitions": [
                {"id": d.get("id", ""), "description": d.get("description", "")}
                for d in defs
            ],
        }
    return {"node_definitions": defs}


# ─── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    log.info("Starting MCP server — transport=SSE host=0.0.0.0 port=9002")
    mcp.run(transport="sse", host="0.0.0.0", port=9002)