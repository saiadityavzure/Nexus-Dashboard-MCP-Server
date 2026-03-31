"""
NDFC MCP Server — v5
Nexus Dashboard 4.1.1g | On-prem @ https://10.212.212.80
Auth: X-Nd-Apikey + X-Nd-Username  (same as v4)

What changed vs v4:
  create_vrf        — auto-assigns L3 VNI + VLAN, full Default_VRF_Universal template, fetches BGP ASN
  attach_vrf        — auto-discovers all leaf switches when serial_numbers omitted
  deploy_vrf        — sends vrfNames as a plain string (fixed payload format)
  create_network    — auto-assigns VLAN + L2 VNI, full Default_Network_Universal template
  attach_network    — auto-discovers all leaf switches when serial_numbers omitted
  deploy_network    — sends networkNames as comma-joined string (fixed payload format)
  provision_interface — rewritten: access / trunk / loopback types, correct nvPairs + endpoint
  deploy_interface  — fabric-level deploy endpoint, deploys all staged changes for a switch
  get_switches      — fabric_name now optional; richer output (health, uptime, CPU, mem)
  get_switch_detail — now takes serial_number only (no fabric_name needed)
  get_vrfs          — richer parsed output (vni, vlan, template, asn)
  get_networks      — richer parsed output (vni, vlan, vrf, gateway, l2_only)
  troubleshoot_wizard — rewritten: network-focused 6-step wizard (deployment → NVE → ARP → routes)
  exec_nxapi        — uses http:// (NX-API default); SWITCH_PASSWORD → NDFC_PASSWORD fallback

Tools from v4 kept as-is (still unique / working):
  test_connection, get_fabrics, get_fabric_detail, get_fabric_summary,
  get_switch_ports, check_port_availability, get_interfaces,
  apply_freeform, deploy_config, get_vrf_attachments, get_network_attachments,
  get_topology, get_alarms, get_events, query_ndfc

Base URLs:
  BASE_MANAGE  = https://10.212.212.80/api/v1/manage
  BASE_NDFC    = https://10.212.212.80/appcenter/cisco/ndfc/api/v1
  BASE_ANALYZE = https://10.212.212.80/api/v1/analyze
"""

import os
import json
import logging
import time
import httpx
from fastmcp import FastMCP
from dotenv import load_dotenv

load_dotenv()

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
# Switch NX-API credentials — SWITCH_PASSWORD first, NDFC_PASSWORD as fallback
SWITCH_USERNAME = os.getenv("SWITCH_USERNAME", "")
SWITCH_PASSWORD = os.getenv("SWITCH_PASSWORD", "") or os.getenv("NDFC_PASSWORD", "")
VERIFY_SSL      = os.getenv("NDFC_VERIFY_SSL", "false").lower() == "true"

BASE_MANAGE  = f"{NDFC_HOST}/api/v1/manage"
BASE_NDFC    = f"{NDFC_HOST}/appcenter/cisco/ndfc/api/v1"
BASE_ANALYZE = f"{NDFC_HOST}/api/v1/analyze"

log.info("=" * 60)
log.info("NDFC MCP Server v5 starting")
log.info("Host       : %s", NDFC_HOST)
log.info("ND user    : %s", ND_USERNAME)
log.info("API key    : %s...%s", API_KEY[:6], API_KEY[-4:] if len(API_KEY) > 10 else "")
log.info("SW user    : %s", SWITCH_USERNAME or f"{ND_USERNAME} (fallback)")
log.info("NX-API pwd : %s", "set" if SWITCH_PASSWORD else "NOT SET — exec_nxapi/troubleshoot NX-API steps will fail")
log.info("Log file   : %s", os.path.abspath(LOG_FILE))
log.info("=" * 60)


# ─── Result logger ────────────────────────────────────────────────────────────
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


# ─── Response normaliser ──────────────────────────────────────────────────────
def wrap(data: dict | list, key: str = "items") -> dict:
    if isinstance(data, list):
        return {key: data, "count": len(data)}
    return data


# ─── HTTP core (NDFC REST API — uses X-Nd-Apikey) ────────────────────────────
def get_headers() -> dict:
    return {
        "X-Nd-Apikey":   API_KEY,
        "X-Nd-Username": ND_USERNAME,
        "Content-Type":  "application/json",
    }


def _request(method: str, url: str, params: dict = None,
             body: dict = None, tool_name: str = "") -> dict | list:
    log.info("─" * 50)
    log.info(">> TOOL    : %s", tool_name or "query_ndfc")
    log.info("   %s %s", method.upper(), url)
    if params:
        log.info("   PARAMS  : %s", params)
    if body:
        safe_body = {k: v for k, v in body.items() if k != "password"} \
                    if isinstance(body, dict) else body
        log.info("   BODY    : %s", safe_body)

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
            if resp.status_code in (401, 403):
                log.error("   ERROR   : %s %s", resp.status_code, msg)
            else:
                log.warning("   ERROR   : %s %s", resp.status_code, msg)
            return {"error": msg, "status_code": resp.status_code}

        if resp.status_code >= 500:
            try:
                detail = resp.json()
            except Exception:
                detail = resp.text
            log.error("   ERROR   : %s Server Error — %s", resp.status_code, detail)
            return {"error": f"NDFC server error ({resp.status_code})", "detail": detail}

        resp.raise_for_status()
        return resp.json()

    except httpx.ConnectError:
        log.error("   ERROR   : Cannot connect to %s", NDFC_HOST)
        return {"error": f"Cannot connect to {NDFC_HOST}"}
    except httpx.TimeoutException:
        log.error("   ERROR   : Request timed out — %s", url)
        return {"error": f"Request timed out: {url}"}
    except Exception as exc:
        log.exception("   ERROR   : Unexpected — %s", exc)
        return {"error": str(exc)}


def get(path: str, base: str = None, params: dict = None,
        tool_name: str = "") -> dict | list:
    return _request("GET", f"{base or BASE_NDFC}{path}",
                    params=params, tool_name=tool_name)


def post(path: str, base: str = None, body=None,
         params: dict = None, tool_name: str = "") -> dict | list:
    return _request("POST", f"{base or BASE_NDFC}{path}",
                    params=params, body=body, tool_name=tool_name)


# ══════════════════════════════════════════════════════════════════════════════
# NX-API — direct switch call (http://{switch_ip}/ins)
# Requires: feature nxapi on the switch + SWITCH_PASSWORD (or NDFC_PASSWORD) in .env
# Uses http:// — standard NX-API port; change to https if your switches require it.
# ══════════════════════════════════════════════════════════════════════════════

def _nxapi_call(switch_ip: str, command: str,
                cmd_type: str = "cli_show_ascii") -> dict:
    if not SWITCH_PASSWORD:
        return {
            "error": "SWITCH_PASSWORD (or NDFC_PASSWORD) not set in .env — required for NX-API",
            "hint":  "Add SWITCH_PASSWORD=<your-switch-password> to .env",
            "switch": switch_ip, "command": command,
        }
    sw_user = SWITCH_USERNAME or ND_USERNAME
    payload = {
        "ins_api": {
            "version":       "1.0",
            "type":          cmd_type,
            "chunk":         "0",
            "sid":           "1",
            "input":         command,
            "output_format": "json",
        }
    }
    log.info("   NX-API  : http://%s → %s", switch_ip, command)
    try:
        with httpx.Client(verify=False, timeout=15) as c:
            resp = c.post(
                f"http://{switch_ip}/ins",
                json=payload,
                auth=(sw_user, SWITCH_PASSWORD),
            )
        if not resp.is_success:
            return {"error": f"NX-API HTTP {resp.status_code}: {resp.text[:300]}",
                    "switch": switch_ip, "command": command}
        data = resp.json()
        out  = data.get("ins_api", {}).get("outputs", {}).get("output", {})
        if isinstance(out, list):
            out = out[0] if out else {}
        body = out.get("body", "") if isinstance(out, dict) else str(out)
        code = out.get("code", "") if isinstance(out, dict) else ""
        msg  = out.get("msg",  "") if isinstance(out, dict) else ""
        if code != "200":
            return {"error": f"NX-API error {code}: {msg}",
                    "switch": switch_ip, "command": command}
        return {"switch": switch_ip, "command": command, "output": str(body)[:4000]}
    except Exception as exc:
        return {"error": str(exc), "switch": switch_ip, "command": command}


# ══════════════════════════════════════════════════════════════════════════════
# LEAF DISCOVERY HELPER
# Used by attach_vrf and attach_network to auto-find leaf serials
# ══════════════════════════════════════════════════════════════════════════════

def _get_leaf_serials(fabric_name: str) -> list[str]:
    """Return serial numbers of all leaf switches in a fabric via NDFC inventory."""
    inv = get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/inventory",
              tool_name="_get_leaf_serials")
    if not isinstance(inv, list):
        log.warning("   LEAFS   : inventory returned non-list — %s", type(inv))
        return []
    serials = [
        s.get("serialNumber") for s in inv
        if s.get("serialNumber") and "leaf" in (s.get("switchRole") or "").lower()
    ]
    log.info("   LEAFS   : found %d leaf serials in fabric '%s'", len(serials), fabric_name)
    return serials


# ══════════════════════════════════════════════════════════════════════════════
# PORT CLASSIFICATION HELPERS (unchanged from v4)
# ══════════════════════════════════════════════════════════════════════════════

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
        "free":      ("free",    True,  "No policy assigned — port is available to provision"),
        "host":      ("in_use",  False, f"Already configured as host port (policy: {port.get('policy')})"),
        "fabric":    ("blocked", False, f"Fabric infrastructure port ({port.get('policy') or port.get('ifType')}) — DO NOT MODIFY"),
        "pc_member": ("blocked", False, f"Member of port-channel {port.get('portChannel')} — configure the PC instead"),
        "vlan":      ("blocked", False, "SVI / VLAN interface — not a physical port"),
        "unknown":   ("warn",    False, f"Unrecognised policy '{port.get('policy')}' — manual review needed"),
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
            "Choose policy: 'access' for access, 'trunk' for trunk, 'loopback' for loopback",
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
    """
    Fetch all ports for a switch using NDFC interface endpoint.
    Returns (ports_list, source_endpoint_description).
    """
    used_endpoints = []

    def norm_admin(val: str) -> str:
        v = (val or "").lower().strip()
        return ("up"   if v in ("true",  "up")   else
                "down" if v in ("false", "down", "administratively down", "admin down") else
                v or "unknown")

    grouped = get("/lan-fabric/rest/interface",
                  params={"serialNumber": serial_number},
                  tool_name="_fetch_ports[policy-grouped]")

    if not isinstance(grouped, list):
        log.warning("   FETCH   : interface endpoint returned non-list: %s", type(grouped))
        return [], "none"

    used_endpoints.append("ndfc/interface")
    ports: list[dict] = []

    for group in grouped:
        policy_name = group.get("policy", "")
        for iface in group.get("interfaces", []):
            nv   = iface.get("nvPairs") or {}
            name = (iface.get("ifName") or nv.get("INTF_NAME", "")).strip()
            if not name:
                continue

            nl = name.lower()
            if   nl.startswith("loopback"):                          iftype = "loopback"
            elif nl.startswith("nve"):                               iftype = "nve"
            elif nl.startswith("vlan"):                              iftype = "svi"
            elif nl.startswith("port-channel") or nl.startswith("po"): iftype = "port-channel"
            elif nl.startswith("mgmt"):                              iftype = "mgmt"
            elif nl.startswith("ethernet"):                          iftype = "ethernet"
            else:                                                    iftype = ""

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

    log.info("   FETCH   : %d total ports from %d policy groups", len(ports), len(grouped))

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
    return deduped, " + ".join(used_endpoints) if used_endpoints else "none"


# ─── MCP Server ───────────────────────────────────────────────────────────────
mcp = FastMCP("ndfc")


# ══════════════════════════════════════════════════════════════════════════════
# CONNECTIVITY
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def test_connection() -> dict:
    """Verify connectivity and auth to NDFC. Returns fabric + switch counts."""
    fabrics  = get("/fabricsSummaryBrief", base=BASE_MANAGE,
                   tool_name="test_connection[fabrics]")
    switches = get("/inventory/switches/summary", base=BASE_MANAGE,
                   tool_name="test_connection[switches]")
    ok = "error" not in str(fabrics) and "error" not in str(switches)
    result = {
        "status":         "ok" if ok else "error",
        "host":           NDFC_HOST,
        "fabric_count":   len(fabrics) if isinstance(fabrics, list) else fabrics,
        "switch_summary": switches,
    }
    log.info("   RESULT  : status=%s", result["status"])
    return result


# ══════════════════════════════════════════════════════════════════════════════
# FABRIC (READ)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_fabrics() -> dict:
    """List all fabrics — name, type, template, replication mode, ASN, status."""
    data = get("/fabricsSummaryBrief", base=BASE_MANAGE, tool_name="get_fabrics")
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
def get_fabric_detail(fabric_name: str) -> dict:
    """
    Full configuration detail for one fabric.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    return get(f"/lan-fabric/rest/control/fabrics/{fabric_name}",
               tool_name="get_fabric_detail")


@mcp.tool()
def get_fabric_summary(fabric_name: str) -> dict:
    """
    Health summary — switch count, operStatus, pending changes.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    return get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/summary",
               tool_name="get_fabric_summary")


# ══════════════════════════════════════════════════════════════════════════════
# SWITCHES (READ)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_switches(fabric_name: str = None) -> dict:
    """
    List switches. Optionally filter by fabric.
    Returns hostname, IP, role, model, serial, NX-OS version, CPU, memory, health, sync status.

    Args:
        fabric_name: Optional — filter to one fabric (e.g. 'site1')
    """
    path = "/lan-fabric/rest/inventory/switches"
    if fabric_name:
        path += f"?fabricName={fabric_name}"
    data = get(path, tool_name="get_switches")
    if isinstance(data, list):
        return {
            "count": len(data),
            "switches": [
                {
                    "hostname":    s.get("logicalName") or s.get("hostname"),
                    "ip":          s.get("ipAddress")   or s.get("mgmtIp"),
                    "role":        s.get("switchRole")   or s.get("role"),
                    "model":       s.get("model"),
                    "serial":      s.get("serialNumber") or s.get("serial"),
                    "version":     s.get("release")      or s.get("nxosVersion"),
                    "fabric":      s.get("fabricName")   or s.get("fabric"),
                    "status":      s.get("operStatus")   or s.get("status"),
                    "sync_status": s.get("ccStatus")     or s.get("syncStatus"),
                    "cpu":         s.get("cpuUsage"),
                    "mem":         s.get("memoryUsage"),
                    "health":      s.get("health"),
                    "uptime":      s.get("upTimeStr"),
                }
                for s in data
            ],
        }
    return data


@mcp.tool()
def get_switch_detail(serial_number: str) -> dict:
    """
    Full detail for one switch by serial number.

    Args:
        serial_number: Switch serial number (e.g. 'FDO12345ABC')
    """
    return get(f"/lan-fabric/rest/inventory/switches/{serial_number}",
               tool_name="get_switch_detail")


# ══════════════════════════════════════════════════════════════════════════════
# PORTS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_switch_ports(fabric_name: str, serial_number: str) -> dict:
    """
    List every port on a switch with availability classification.
    Returns: ports (all), available_ports (free only), summary (counts).

    Port roles: free | host | fabric | pc_member | vlan | unknown

    Args:
        fabric_name:   Fabric the switch belongs to (e.g. 'site1')
        serial_number: Switch serial number (e.g. 'FDO12345ABC')
    """
    log.info("─" * 50)
    log.info(">> TOOL    : get_switch_ports")
    log.info("   fabric=%s  serial=%s", fabric_name, serial_number)

    ports, used_endpoint = _fetch_and_normalise_ports(fabric_name, serial_number)
    if not ports:
        return {"error": "All interface endpoints failed or returned no data",
                "serial_number": serial_number, "fabric_name": fabric_name}

    classified = []
    for p in ports:
        verdict = _port_verdict(p)
        p["role"]              = verdict["role"]
        p["verdict"]           = verdict["verdict"]
        p["safe_to_provision"] = verdict["safe_to_provision"]
        p["verdict_reason"]    = verdict["reason"]
        classified.append(p)

    available = [
        {"ifName": p["ifName"], "ifType": p["ifType"],
         "adminState": p["adminState"], "operState": p["operState"],
         "speed": p["speed"], "description": p["description"]}
        for p in classified if p["verdict"] == "free"
    ]

    role_counts = {}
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
        "oper_up":         sum(1 for p in classified if p["operState"]  == "up"),
        "source_endpoint": used_endpoint,
    }

    compact_ports = [
        {
            "ifName":      p["ifName"],
            "ifType":      p["ifType"],
            "role":        p["role"],
            "verdict":     p["verdict"],
            "adminState":  p["adminState"],
            "policy":      p["policy"],
            "description": p["description"],
            "vlan":        p["vlan"],
        }
        for p in classified
    ]

    result = {
        "serial_number":   serial_number,
        "fabric_name":     fabric_name,
        "summary":         summary,
        "available_ports": available,
        "ports":           compact_ports,
    }
    log.info("   RESULT  : total=%d  provisionable=%d  in_use=%d  blocked=%d",
             summary["total"], summary["provisionable"],
             summary["in_use"], summary["fabric_blocked"])
    log_result("get_switch_ports", result)
    return result


@mcp.tool()
def check_port_availability(fabric_name: str, serial_number: str,
                            port_name: str) -> dict:
    """
    Safety gate — check whether a specific port can be provisioned.
    Call this BEFORE provision_interface.

    Verdicts: free | in_use | blocked | warn | not_found

    Args:
        fabric_name:   Fabric the switch belongs to
        serial_number: Switch serial number
        port_name:     Interface name to check (e.g. 'Ethernet1/10' or '1/10')
    """
    log.info("─" * 50)
    log.info(">> TOOL    : check_port_availability")
    log.info("   fabric=%s  serial=%s  port=%s", fabric_name, serial_number, port_name)

    ports, used_endpoint = _fetch_and_normalise_ports(fabric_name, serial_number)
    if not ports:
        return {"error": "Could not retrieve ports from NDFC",
                "serial_number": serial_number, "port_name": port_name}

    def normalise(name: str) -> str:
        n, nl = name.strip(), name.strip().lower()
        if nl.startswith("ethernet"):      return "Ethernet" + n[len("ethernet"):]
        if n[0].isdigit():                 return f"Ethernet{n}"
        if nl.startswith("e") and "/" in n: return f"Ethernet{n[1:]}"
        return n

    search  = normalise(port_name).lower()
    matched = next((p for p in ports if p["ifName"].lower() == search), None)

    if matched is None:
        similar = [p["ifName"] for p in ports
                   if search.split("/")[-1] in p["ifName"]][:5]
        result = {
            "port_name": port_name, "verdict": "not_found",
            "safe_to_provision": False,
            "reason": f"Port '{port_name}' not found on this switch.",
            "suggestion": f"Did you mean: {similar}" if similar else "Check port name.",
            "serial_number": serial_number, "fabric_name": fabric_name,
        }
        log.warning("   RESULT  : NOT FOUND  similar=%s", similar)
        log_result("check_port_availability", result)
        return result

    verdict = _port_verdict(matched)
    result  = {**verdict, "serial_number": serial_number,
               "fabric_name": fabric_name, "source_endpoint": used_endpoint,
               "next_steps": _next_steps(verdict["verdict"], matched)}
    log.info("   RESULT  : port=%s  verdict=%s  safe=%s",
             port_name, verdict["verdict"], verdict["safe_to_provision"])
    log_result("check_port_availability", result)
    return result


# ══════════════════════════════════════════════════════════════════════════════
# INTERFACES
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_interfaces(serial_number: str = None, fabric_name: str = None) -> dict:
    """
    Interface overview. Filter by switch serial or fabric.

    Args:
        serial_number: Filter to one switch (optional)
        fabric_name:   Filter to one fabric (optional)
    """
    params = []
    if serial_number:
        params.append(f"serialNumber={serial_number}")
    if fabric_name:
        params.append(f"fabricName={fabric_name}")
    path = "/lan-fabric/rest/interface" + ("?" + "&".join(params) if params else "")
    data = get(path, tool_name="get_interfaces")
    return {"count": len(data) if isinstance(data, list) else 0, "interfaces": data}


@mcp.tool()
def provision_interface(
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
) -> dict:
    """
    Provision an interface on a switch: access port, trunk port, or loopback.
    Stages the config in NDFC — call deploy_interface afterwards to push to device.

    if_type values:
      - 'access'   → int_access_host policy. Requires vlan_id.
      - 'trunk'    → int_trunk_host policy. Provide allowed_vlans (e.g. '100,200-300' or 'all').
      - 'loopback' → int_loopback policy. Provide vrf_name and ip_address (e.g. '10.1.1.1/32').

    Args:
        fabric_name:    Fabric the switch belongs to
        serial_number:  Switch serial number
        interface_name: Interface name (e.g. 'Ethernet1/1' or 'Loopback10')
        if_type:        Interface type — 'access', 'trunk', or 'loopback'
        vlan_id:        VLAN ID for access ports
        allowed_vlans:  Allowed VLAN range for trunk ports (e.g. '100,200-300' or 'all')
        vrf_name:       VRF name for loopback interfaces
        ip_address:     IP/prefix for loopback (e.g. '10.1.1.1/32')
        description:    Optional interface description
        admin_up:       True = admin up / no shutdown (default)
    """
    policy_map = {
        "access":   "int_access_host",
        "trunk":    "int_trunk_host",
        "loopback": "int_loopback",
    }
    policy = policy_map.get(if_type.lower())
    if not policy:
        return {"error": f"Unknown if_type '{if_type}'. Use: access, trunk, loopback."}

    if if_type.lower() == "loopback":
        iface_type = "INTERFACE_LOOPBACK"
        ip_parts = (ip_address or "").split("/")
        nv = {
            "IP":          ip_parts[0] if ip_parts else "",
            "PREFIX":      ip_parts[1] if len(ip_parts) > 1 else "32",
            "VRF":         vrf_name or "",
            "ADMIN_STATE": "true" if admin_up else "false",
            "DESC":        description,
        }
    elif if_type.lower() == "trunk":
        iface_type = "INTERFACE_ETHERNET"
        nv = {
            "ALLOWED_VLANS":         allowed_vlans or (str(vlan_id) if vlan_id else "all"),
            "ADMIN_STATE":           "true" if admin_up else "false",
            "DESC":                  description,
            "MTU":                   "jumbo",
            "BPDUGUARD_ENABLED":     "no",
            "PORTTYPE_FAST_ENABLED": "true",
        }
    else:  # access
        iface_type = "INTERFACE_ETHERNET"
        nv = {
            "VLAN":                  str(vlan_id or "1"),
            "ADMIN_STATE":           "true" if admin_up else "false",
            "DESC":                  description,
            "MTU":                   "jumbo",
            "SPEED":                 "Auto",
            "BPDUGUARD_ENABLED":     "yes",
            "PORTTYPE_FAST_ENABLED": "true",
        }

    body = [{
        "ifName":        interface_name,
        "fabricName":    fabric_name,
        "serialNumber":  serial_number,
        "interfaceType": iface_type,
        "policy":        policy,
        "nvPairs":       nv,
    }]

    result = post(
        f"/lan-fabric/rest/control/fabrics/{fabric_name}/interfaces",
        body=body,
        tool_name="provision_interface",
    )

    if isinstance(result, dict) and "error" not in result:
        result["next_step"] = (
            f"Interface '{interface_name}' staged. "
            f"Call deploy_interface(fabric_name='{fabric_name}', serial_number='{serial_number}') "
            "to push config to the device."
        )
    log_result("provision_interface", result)
    return result


@mcp.tool()
def deploy_interface(fabric_name: str, serial_number: str) -> dict:
    """
    Deploy all staged interface changes for a switch to the device.
    Run after provision_interface to make the changes live.

    Args:
        fabric_name:   Fabric the switch belongs to
        serial_number: Switch serial number
    """
    body = {"serialNumbers": [serial_number]}
    result = post(
        f"/lan-fabric/rest/control/fabrics/{fabric_name}/interfaces/deploy",
        body=body,
        tool_name="deploy_interface",
    )
    log_result("deploy_interface", result)
    return result


# ══════════════════════════════════════════════════════════════════════════════
# FREEFORM CONFIG — push raw NX-OS config via NDFC policy engine
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def apply_freeform(fabric_name: str, serial_number: str,
                   config_text: str, description: str = "") -> dict:
    """
    Push raw NX-OS configuration to a switch via NDFC's switch_freeform policy.
    Goes through NDFC — no switch password needed.
    Call deploy_config() after to push the staged config to the device.

    Example config_text:
      interface Ethernet1/10
        description server-01
        switchport
        switchport mode access
        switchport access vlan 100
        no shutdown

    Args:
        fabric_name:   Fabric the switch belongs to
        serial_number: Switch serial number
        config_text:   Raw NX-OS configuration block
        description:   Optional label shown in NDFC UI
    """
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
    result = post("/lan-fabric/rest/control/policies", body=body,
                  tool_name="apply_freeform")
    if isinstance(result, dict) and "error" not in result:
        result["next_step"] = (
            "Config staged in NDFC. Call deploy_config(fabric_name, [serial_number]) "
            "to push it to the device."
        )
    log_result("apply_freeform", result)
    return result


@mcp.tool()
def deploy_config(fabric_name: str, serial_numbers: list[str] = None) -> dict:
    """
    Deploy staged configuration (including freeform) to switches.
    Call after apply_freeform to push the config live to devices.

    Args:
        fabric_name:    Fabric name
        serial_numbers: Specific switches to deploy to (omit = all switches in fabric)
    """
    body: dict = {"forceShowRun": False, "inclAllMSDSwitches": False}
    if serial_numbers:
        body["serialNumbers"] = serial_numbers
    result = post(
        f"/lan-fabric/rest/control/fabrics/{fabric_name}/config-deploy",
        body=body, tool_name="deploy_config"
    )
    log_result("deploy_config", result)
    return result


# ══════════════════════════════════════════════════════════════════════════════
# NX-API — LIVE SWITCH DATA (direct to switch, bypasses NDFC)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def exec_nxapi(switch_ip: str, command: str,
               cmd_type: str = "cli_show_ascii") -> dict:
    """
    Run any NX-OS command directly on a switch via NX-API JSON-RPC (http://<ip>/ins).
    Connects directly to the switch management IP — bypasses NDFC.
    Requires: 'feature nxapi' on switch + SWITCH_PASSWORD (or NDFC_PASSWORD) in .env.

    Common commands:
      show version
      show ip arp vrf <VRF>
      show bgp summary
      show nve peers
      show vxlan
      show interface status
      show ip interface brief vrf <VRF>
      show ip route vrf <VRF>
      show mac address-table
      show processes cpu | head 15
      show system resources
      show lldp neighbors

    Args:
        switch_ip:  Switch management IP (e.g. '10.212.212.10')
        command:    NX-OS CLI command
        cmd_type:   'cli_show_ascii' for show commands (default),
                    'cli_conf' for config commands
    """
    result = _nxapi_call(switch_ip, command, cmd_type)
    log_result("exec_nxapi", result)
    return result


# ══════════════════════════════════════════════════════════════════════════════
# VRFs
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_vrfs(fabric_name: str) -> dict:
    """
    List all VRFs in a fabric — name, VNI, VLAN, status, template, ASN.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    data = get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs",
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
                "name":     v.get("vrfName"),
                "vni":      v.get("vrfId") or cfg.get("vrfSegmentId"),
                "vlan":     cfg.get("vrfVlanId"),
                "status":   v.get("vrfStatus") or v.get("status"),
                "template": v.get("vrfTemplate"),
                "asn":      cfg.get("asn"),
            })
        return {"fabric": fabric_name, "count": len(result), "vrfs": result}
    return data


@mcp.tool()
def get_vrf_attachments(fabric_name: str) -> dict:
    """
    Show which switches VRFs are deployed to in a fabric.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    data = get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs/attachments",
               tool_name="get_vrf_attachments")
    return {"fabric": fabric_name, "attachments": data}


@mcp.tool()
def create_vrf(
    fabric_name: str,
    vrf_name: str,
    description: str = "",
    vrf_id: int = None,
    vlan_id: int = None,
) -> dict:
    """
    Create a new VRF using Default_VRF_Universal template.
    Auto-assigns L3 VNI (50001+) and VLAN ID (3001+) if not provided.
    Fetches the fabric BGP ASN automatically.
    This is step 1 of 3 — always follow with attach_vrf then deploy_vrf.

    Args:
        fabric_name: Fabric to create the VRF in (e.g. 'site1')
        vrf_name:    VRF name — alphanumeric, underscores and hyphens only
        description: Optional description
        vrf_id:      Optional L3 VNI / segment ID (auto-assigned if omitted)
        vlan_id:     Optional VLAN ID (auto-assigned if omitted)
    """
    # ── Auto-assign IDs by checking what's already in use ─────────────────────
    existing = get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs",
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

    # ── Fetch fabric BGP ASN ──────────────────────────────────────────────────
    asn = "65001"
    try:
        fab = get(f"/lan-fabric/rest/control/fabrics/{fabric_name}",
                  tool_name="create_vrf[get_fabric_asn]")
        if isinstance(fab, dict):
            asn = fab.get("nvPairs", {}).get("BGP_AS", asn)
    except Exception:
        pass

    template_config = json.dumps({
        "advertiseDefaultRouteFlag":      "true",
        "vrfVlanId":                      str(vlan),
        "isRPExternal":                   "false",
        "bgpLogNeighborChange":           "false",
        "vrfDescription":                 description,
        "vrfSegmentId":                   str(seg_id),
        "maxBgpPaths":                    "1",
        "maxIbgpPaths":                   "2",
        "bgpAsOverride":                  "false",
        "bgpDisablePeerAsCheck":          "false",
        "ipv6LinkLocalFlag":              "true",
        "vrfRouteMap":                    "fabric-rmap-redist-subnet",
        "trmV6Enabled":                   "false",
        "bgpAllowAsInNum":                "3",
        "dsVni":                          "",
        "ENABLE_NETFLOW":                 "false",
        "configureStaticDefaultRouteFlag": "true",
        "deviceSupportL3VniNoVlan":       "false",
        "tag":                            "12345",
        "trmBGWMSiteEnabled":             "false",
        "nveId":                          "1",
        "enableL3VniNoVlan":              "false",
        "bgpSoftReconfigAlways":          "false",
        "bgpAllowAsIn":                   "false",
        "NETFLOW_MONITOR":                "",
        "v6VrfRouteMap":                  "fabric-rmap-redist-subnet",
        "bgpPassword":                    "",
        "mtu":                            "9216",
        "advertiseHostRouteFlag":         "true",
        "vrfVlanName":                    "",
        "trmEnabled":                     "false",
        "asn":                            str(asn),
        "enableBgpBestPathEcmp":          "false",
        "vrfIntfDescription":             "",
        "vrfName":                        vrf_name,
    })

    body = {
        "fabric":               fabric_name,
        "vrfName":              vrf_name,
        "vrfTemplate":          "Default_VRF_Universal",
        "vrfExtensionTemplate": "Default_VRF_Extension_Universal",
        "vrfTemplateConfig":    template_config,
        "vrfId":                seg_id,
        "hierarchicalKey":      fabric_name,
        "serviceVrfTemplate":   None,
    }

    result = post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs",
        body=body, tool_name="create_vrf",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":    "created",
            "vrfName":   vrf_name,
            "fabric":    fabric_name,
            "segmentId": seg_id,
            "vlanId":    vlan,
            "next_step": "Call attach_vrf, then deploy_vrf to make it live.",
        })
    log_result("create_vrf", result)
    return result


@mcp.tool()
def attach_vrf(
    fabric_name: str,
    vrf_name: str,
    serial_numbers: list[str] = None,
) -> dict:
    """
    Attach a VRF to switches in a fabric.
    Step 2 of 3 — run after create_vrf, before deploy_vrf.
    If serial_numbers is empty or omitted, attaches to ALL leaf switches automatically.

    Args:
        fabric_name:    Fabric name
        vrf_name:       VRF name to attach
        serial_numbers: List of switch serial numbers. Leave empty to attach to all leafs.
    """
    # ── Look up the VRF VLAN ID ───────────────────────────────────────────────
    vlan_id = 0
    try:
        vrfs = get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs",
                   tool_name="attach_vrf[lookup_vlan]")
        for v in (vrfs if isinstance(vrfs, list) else []):
            if v.get("vrfName") == vrf_name:
                cfg = json.loads(v.get("vrfTemplateConfig", "{}"))
                vlan_id = int(cfg.get("vrfVlanId", 0))
                break
    except Exception:
        pass

    # ── Auto-discover leaf switches if none provided ──────────────────────────
    serials = list(serial_numbers) if serial_numbers else []
    if not serials:
        serials = _get_leaf_serials(fabric_name)
        if not serials:
            return {"error": f"No leaf switches found in fabric '{fabric_name}' — provide serial_numbers manually."}

    lan_attach_list = [
        {
            "fabric": fabric_name, "vrfName": vrf_name,
            "serialNumber": s, "vlan": vlan_id, "freeformConfig": "",
            "deployment": True, "extensionValues": "", "instanceValues": "",
            "isAttached": True,
        }
        for s in serials
    ]

    body = [{"vrfName": vrf_name, "lanAttachList": lan_attach_list}]
    result = post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs/attachments",
        body=body, tool_name="attach_vrf",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":    "attached",
            "vrfName":   vrf_name,
            "fabric":    fabric_name,
            "vlanId":    vlan_id,
            "switches":  serials,
            "next_step": "Call deploy_vrf to push config to devices.",
        })
    log_result("attach_vrf", result)
    return result


@mcp.tool()
def deploy_vrf(fabric_name: str, vrf_name: str) -> dict:
    """
    Deploy a VRF to all attached switches — pushes configuration to devices, making it live.
    Step 3 of 3 — run after attach_vrf.

    Args:
        fabric_name: Fabric name
        vrf_name:    VRF name to deploy
    """
    # vrfNames must be a plain string, not a list
    body = {"vrfNames": vrf_name}
    result = post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs/deployments",
        body=body, tool_name="deploy_vrf",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({"status": "deployed", "vrfName": vrf_name, "fabric": fabric_name})
    log_result("deploy_vrf", result)
    return result


# ══════════════════════════════════════════════════════════════════════════════
# NETWORKS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_networks(fabric_name: str) -> dict:
    """
    List all overlay networks — VLAN, VNI, VRF, anycast gateway, L2/L3, status.

    Args:
        fabric_name: Fabric name
    """
    data = get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks",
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
                "vni":      n.get("networkId") or cfg.get("vni"),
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
def get_network_attachments(fabric_name: str) -> dict:
    """
    Show which leaf switches each network is deployed to in a fabric.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    data = get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks/attachments",
               tool_name="get_network_attachments")
    return {"fabric": fabric_name, "attachments": data}


@mcp.tool()
def create_network(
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
    Create a new overlay network (VLAN/VNI) using Default_Network_Universal.
    Auto-assigns VLAN (100+) and L2 VNI (30001+) if not provided.
    For L3 networks provide a gateway IP (anycast gateway). For L2 set is_layer2=True.
    This is step 1 of 3 — always follow with attach_network then deploy_network.

    Args:
        fabric_name:  Fabric to create the network in
        network_name: Network name — alphanumeric, underscores and hyphens only
        vrf_name:     VRF name this network belongs to (required for L3)
        gateway_ip:   Anycast gateway IP/prefix e.g. '10.1.100.1/24' (L3 only)
        is_layer2:    True for L2-only network with no IP gateway
        vlan_id:      Optional VLAN ID (auto-assigned if omitted)
        vni:          Optional L2 VNI (auto-assigned if omitted)
        description:  Optional description
    """
    # ── Auto-assign IDs ───────────────────────────────────────────────────────
    existing = get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks",
                   tool_name="create_network[get_existing]")
    used_vlans, used_vnis = set(), set()
    if isinstance(existing, list):
        for n in existing:
            cfg_str = n.get("networkTemplateConfig", "{}")
            try:
                cfg = json.loads(cfg_str) if isinstance(cfg_str, str) else cfg_str
                used_vlans.add(int(cfg.get("vlanId", 0)))
                used_vnis.add( int(cfg.get("vni",    0)))
            except Exception:
                pass

    vlan = vlan_id or next(i for i in range(100,   4000)  if i not in used_vlans)
    v    = vni     or next(i for i in range(30001, 39000) if i not in used_vnis)
    gw   = gateway_ip if (gateway_ip and not is_layer2) else ""

    template_config = json.dumps({
        "gatewayIpAddress":      gw,
        "gatewayIpV6Address":    "",
        "vlanName":              f"VLAN{vlan}",
        "intfDescription":       description,
        "mtu":                   "9216",
        "tag":                   "12345",
        "vlanId":                str(vlan),
        "vni":                   str(v),
        "suppressArp":           "false",
        "enableIR":              "false",
        "trmEnabled":            "false",
        "rtBothAuto":            "false",
        "isLayer2Only":          "true" if is_layer2 else "false",
        "vrfDhcp":               "",
        "vrfDhcp2":              "",
        "vrfDhcp3":              "",
        "loopbackId":            "",
        "mcastGroup":            "",
        "dhcpServerAddr1":       "",
        "dhcpServerAddr2":       "",
        "dhcpServerAddr3":       "",
        "multicastGroupAddress": "",
        "trmBGWMSiteEnabled":    "false",
        "ENABLE_NETFLOW":        "false",
        "NETFLOW_MONITOR":       "",
        "nveId":                 "1",
        "segmentId":             str(v),
    })

    body = {
        "fabric":                   fabric_name,
        "networkName":              network_name,
        "displayName":              network_name,
        "networkId":                v,
        "networkTemplate":          "Default_Network_Universal",
        "networkExtensionTemplate": "Default_Network_Extension_Universal",
        "networkTemplateConfig":    template_config,
        "vrf":                      vrf_name if not is_layer2 else "",
    }

    result = post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks",
        body=body, tool_name="create_network",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":      "created",
            "networkName": network_name,
            "fabric":      fabric_name,
            "vlanId":      vlan,
            "vni":         v,
            "gateway":     gw,
            "vrf":         vrf_name,
            "next_step":   "Call attach_network, then deploy_network to make it live.",
        })
    log_result("create_network", result)
    return result


@mcp.tool()
def attach_network(
    fabric_name: str,
    network_name: str,
    serial_numbers: list[str] = None,
) -> dict:
    """
    Attach a network to leaf switches in a fabric.
    Step 2 of 3 — run after create_network, before deploy_network.
    If serial_numbers is empty or omitted, attaches to ALL leaf switches automatically.

    Args:
        fabric_name:    Fabric name
        network_name:   Network name to attach
        serial_numbers: Switch serial numbers. Leave empty to attach to all leafs.
    """
    # ── Look up the network VLAN ID ───────────────────────────────────────────
    vlan_id = 0
    try:
        nets = get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks",
                   tool_name="attach_network[lookup_vlan]")
        for n in (nets if isinstance(nets, list) else []):
            if n.get("networkName") == network_name:
                cfg = json.loads(n.get("networkTemplateConfig", "{}"))
                vlan_id = int(cfg.get("vlanId", 0))
                break
    except Exception:
        pass

    # ── Auto-discover leaf switches if none provided ──────────────────────────
    serials = list(serial_numbers) if serial_numbers else []
    if not serials:
        serials = _get_leaf_serials(fabric_name)
        if not serials:
            return {"error": f"No leaf switches found in fabric '{fabric_name}' — provide serial_numbers manually."}

    lan_attach_list = [
        {
            "fabric": fabric_name, "networkName": network_name,
            "serialNumber": s, "vlan": vlan_id, "freeformConfig": "",
            "deployment": True, "extensionValues": "", "instanceValues": "",
            "isAttached": True,
        }
        for s in serials
    ]

    body = [{"networkName": network_name, "lanAttachList": lan_attach_list}]
    result = post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks/attachments",
        body=body, tool_name="attach_network",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({
            "status":      "attached",
            "networkName": network_name,
            "fabric":      fabric_name,
            "vlanId":      vlan_id,
            "switches":    serials,
            "next_step":   "Call deploy_network to push config to devices.",
        })
    log_result("attach_network", result)
    return result


@mcp.tool()
def deploy_network(fabric_name: str, network_names: list[str]) -> dict:
    """
    Push network config to devices and make it live.
    Step 3 of 3 — run after attach_network.

    Args:
        fabric_name:   Fabric name
        network_names: List of network names to deploy (e.g. ['PROD_NET_100'])
    """
    # networkNames must be a comma-joined string
    body = {"networkNames": ",".join(network_names)}
    result = post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks/deployments",
        body=body, tool_name="deploy_network",
    )
    if isinstance(result, dict) and "error" not in result:
        result.update({"status": "deployed", "networkNames": network_names, "fabric": fabric_name})
    log_result("deploy_network", result)
    return result


# ══════════════════════════════════════════════════════════════════════════════
# TOPOLOGY & ALARMS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_topology(fabric_name: str) -> dict:
    """
    Spine-leaf topology — switches (nodes) + inter-switch links (edges).

    Args:
        fabric_name: Fabric name
    """
    switches = get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/switches",
                   tool_name="get_topology[switches]")
    links    = get("/lan-fabric/rest/control/links",
                   params={"fabricName": fabric_name},
                   tool_name="get_topology[links]")
    result = {
        "fabric":   fabric_name,
        "switches": switches if not isinstance(switches, dict) or "error" not in switches else [],
        "links":    links    if not isinstance(links,    dict) or "error" not in links    else [],
    }
    sw_count = len(result["switches"]) if isinstance(result["switches"], list) else 0
    lk_count = len(result["links"])    if isinstance(result["links"],    list) else 0
    log.info("   RESULT  : fabric=%s  switches=%d  links=%d", fabric_name, sw_count, lk_count)
    return result


@mcp.tool()
def get_alarms(fabric_name: str = "", severity: str = "") -> dict:
    """
    Active anomalies and alarms with severity.

    Args:
        fabric_name: Filter by fabric name (optional)
        severity:    critical | major | minor | warning (optional)
    """
    params = {}
    if fabric_name: params["fabricName"] = fabric_name
    if severity:    params["severity"]   = severity
    return wrap(get("/anomalies/details", base=BASE_ANALYZE,
               params=params, tool_name="get_alarms"), key="alarms")


@mcp.tool()
def get_events(fabric_name: str = "") -> dict:
    """
    Fabric audit log / event records.

    Args:
        fabric_name: Filter by fabric name (optional)
    """
    path = (
        f"/lan-fabric/rest/control/fabrics/{fabric_name}/events"
        if fabric_name
        else f"{BASE_NDFC}/fm/events"
    )
    # For the fabric-scoped path use BASE_NDFC implicitly; for the global path pass full URL
    if fabric_name:
        data = get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/events",
                   tool_name="get_events")
    else:
        data = get("/fm/events", tool_name="get_events")
    return wrap(data, key="events")


# ══════════════════════════════════════════════════════════════════════════════
# TROUBLESHOOT WIZARD — Network-focused 6-step holistic health check
# Steps 1-2: NDFC REST API (always available)
# Steps 3-6: NX-API direct (needs switch_ip(s) — auto-discovered from inventory)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def troubleshoot_wizard(
    fabric_name: str,
    network_name: str,
    vrf_name: str = "default",
    host_ip: str = "",
) -> dict:
    """
    Run a 6-step holistic troubleshooting wizard for host reachability in a network.

    Step 1 — Network deployed?      NDFC: checks networkStatus of the named network
    Step 2 — Network attachments?   NDFC: checks lanAttachList — how many leafs have it deployed
    Step 3 — NVE/VXLAN state        NX-API: 'show nve peers' on up to 3 leafs
    Step 4 — IP interface status    NX-API: 'show ip interface brief vrf <vrf>' on up to 3 leafs
    Step 5 — ARP table              NX-API: 'show ip arp vrf <vrf>' — optionally checks host_ip
    Step 6 — Route table            NX-API: 'show ip route [<host_ip>] vrf <vrf>' on up to 3 leafs

    Args:
        fabric_name:  Fabric name (e.g. 'site1')
        network_name: Network/VLAN name to troubleshoot (e.g. 'PROD_NET_100')
        vrf_name:     VRF for ARP/route checks (default: 'default')
        host_ip:      Optional host IP to search for in ARP table (e.g. '10.1.100.10')
    """
    log.info("─" * 50)
    log.info(">> TOOL    : troubleshoot_wizard")
    log.info("   fabric=%s  network=%s  vrf=%s  host=%s",
             fabric_name, network_name, vrf_name, host_ip or "n/a")

    steps = []

    def step(name: str, status: str, detail):
        steps.append({"step": name, "status": status, "detail": detail})
        log.info("   STEP    : %-28s → %s", name, status.upper())

    # ── Step 1: Network deployed? ──────────────────────────────────────────────
    try:
        nets = get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks",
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

    # ── Step 2: Network attachments ────────────────────────────────────────────
    try:
        attachments = get(
            f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks/attachments",
            tool_name="troubleshoot[2_network_attachments]",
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

    # ── Collect leaf IPs for NX-API steps ─────────────────────────────────────
    leaf_list = []
    try:
        inv = get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/inventory",
                  tool_name="troubleshoot[leaf_discovery]")
        if isinstance(inv, list):
            leaf_list = [
                {"name": s.get("logicalName", "?"), "ip": s.get("ipAddress", "")}
                for s in inv
                if s.get("ipAddress") and "leaf" in (s.get("switchRole") or "").lower()
            ]
        log.info("   LEAFS   : found %d leafs for NX-API steps", len(leaf_list))
    except Exception:
        pass

    # ── Step 3: NVE/VXLAN state ───────────────────────────────────────────────
    if leaf_list:
        nve = {
            sw["name"]: _nxapi_call(sw["ip"], "show nve peers").get("output", "error")
            for sw in leaf_list[:3]
        }
        step("NVE/VXLAN State", "ok", nve)
    else:
        step("NVE/VXLAN State", "warn",
             "No leaf switches found in inventory — add switch_ip or check roles")

    # ── Step 4: IP interface status ────────────────────────────────────────────
    if leaf_list:
        intf = {
            sw["name"]: _nxapi_call(sw["ip"],
                                    f"show ip interface brief vrf {vrf_name}").get("output", "error")
            for sw in leaf_list[:3]
        }
        step("IP Interfaces", "ok", intf)
    else:
        step("IP Interfaces", "warn", "No leaf switches found")

    # ── Step 5: ARP table ─────────────────────────────────────────────────────
    if leaf_list:
        arp = {
            sw["name"]: _nxapi_call(sw["ip"],
                                    f"show ip arp vrf {vrf_name}").get("output", "error")
            for sw in leaf_list[:3]
        }
        found  = host_ip and any(host_ip in str(v) for v in arp.values())
        detail = dict(arp)
        if host_ip:
            detail["host_check"] = (
                f"Host {host_ip} {'FOUND ✓' if found else 'NOT FOUND ✗'} in ARP tables"
            )
        step("ARP Table", "ok" if not host_ip or found else "fail", detail)
    else:
        step("ARP Table", "warn", "No leaf switches found")

    # ── Step 6: Route table ────────────────────────────────────────────────────
    if leaf_list:
        cmd = (f"show ip route {host_ip} vrf {vrf_name}"
               if host_ip else f"show ip route vrf {vrf_name}")
        routes = {
            sw["name"]: _nxapi_call(sw["ip"], cmd).get("output", "error")
            for sw in leaf_list[:3]
        }
        step("Route Table", "ok", routes)
    else:
        step("Route Table", "warn", "No leaf switches found")

    overall = (
        "pass"  if all(s["status"] == "ok"   for s in steps) else
        "fail"  if any(s["status"] == "fail"  for s in steps) else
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


# ══════════════════════════════════════════════════════════════════════════════
# GENERIC PASSTHROUGH
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def query_ndfc(path: str, method: str = "GET",
               api: str = "ndfc",
               body: dict = None, params: dict = None) -> dict:
    """
    Raw GET or POST to any NDFC REST endpoint.

    Args:
        path:   Full API path (e.g. '/appcenter/cisco/ndfc/api/v1/lan-fabric/rest/control/fabrics')
        method: 'GET' or 'POST' (default: GET)
        api:    Base URL — 'ndfc' (default) | 'manage' | 'analyze'
        body:   JSON body for POST (optional)
        params: Query parameters (optional)
    """
    base_map = {"ndfc": BASE_NDFC, "manage": BASE_MANAGE, "analyze": BASE_ANALYZE}
    base = base_map.get(api.lower(), BASE_NDFC)
    if method.upper() == "POST":
        return wrap(post(path, base=base, body=body, params=params,
                    tool_name="query_ndfc"))
    return wrap(get(path, base=base, params=params, tool_name="query_ndfc"))


# ─── Entry point ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    log.info("Starting MCP server — transport=SSE host=0.0.0.0 port=9002")
    mcp.run(transport="sse", host="0.0.0.0", port=9002)