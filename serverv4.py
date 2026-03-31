"""
NDFC MCP Server — v4 (final)
Nexus Dashboard 4.1.1g | On-prem @ https://10.212.212.80
Auth: X-Nd-Apikey + X-Nd-Username

Base URLs:
  BASE_MANAGE  = https://10.212.212.80/api/v1/manage
  BASE_NDFC    = https://10.212.212.80/appcenter/cisco/ndfc/api/v1
  BASE_ANALYZE = https://10.212.212.80/api/v1/analyze

Tools (30 total):
  Connectivity : test_connection
  Fabric       : get_fabrics, get_fabric_detail, get_fabric_summary
  Switches     : get_switches, get_switch_detail
  Ports        : get_switch_ports, check_port_availability
  Interfaces   : get_interfaces, provision_interface, deploy_interface
  Freeform     : apply_freeform, deploy_config                       ← NEW
  NX-API       : exec_nxapi                                          ← NEW
  VRFs         : get_vrfs, get_vrf_attachments, create_vrf, attach_vrf, deploy_vrf
  Networks     : get_networks, get_network_attachments, create_network, attach_network, deploy_network
  Topology     : get_topology, get_alarms, get_events
  Troubleshoot : troubleshoot_wizard                                 ← NEW
  Generic      : query_ndfc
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
NDFC_HOST        = os.getenv("NDFC_HOST",     "https://10.212.212.80")
API_KEY          = os.getenv("NDFC_API_KEY",  "")
ND_USERNAME      = os.getenv("NDFC_USERNAME", "admin")
SWITCH_USERNAME  = os.getenv("SWITCH_USERNAME", "")   # switch basic auth for NX-API (falls back to NDFC_USERNAME)
SWITCH_PASSWORD  = os.getenv("SWITCH_PASSWORD",  "")   # switch basic auth for NX-API (separate from NDFC API key)
VERIFY_SSL       = os.getenv("NDFC_VERIFY_SSL", "false").lower() == "true"

BASE_MANAGE  = f"{NDFC_HOST}/api/v1/manage"
BASE_NDFC    = f"{NDFC_HOST}/appcenter/cisco/ndfc/api/v1"
BASE_ANALYZE = f"{NDFC_HOST}/api/v1/analyze"

log.info("=" * 60)
log.info("NDFC MCP Server v4 (final) starting")
log.info("Host       : %s", NDFC_HOST)
log.info("ND user    : %s", ND_USERNAME)
log.info("API key    : %s...%s", API_KEY[:6], API_KEY[-4:] if len(API_KEY) > 10 else "")
log.info("SW user    : %s", SWITCH_USERNAME or f"{ND_USERNAME} (fallback)")
log.info("NX-API pwd : %s", "set" if SWITCH_PASSWORD else "NOT SET — exec_nxapi/troubleshoot NX-API steps will fail")
log.info("Log file   : %s", os.path.abspath(LOG_FILE))
log.info("=" * 60)


# ─── Result logger ────────────────────────────────────────────────────────────
def log_result(tool_name: str, data: dict | list) -> None:
    """
    Log a concise summary of the result returned to the LLM.
    Full JSON dump is only printed for errors or when NDFC_LOG_FULL=true.
    """
    log_full = os.getenv("NDFC_LOG_FULL", "false").lower() == "true"

    if isinstance(data, dict) and "error" in data:
        log.warning("   RESULT  : ERROR — %s", data.get("error", ""))
        log.warning("   PAYLOAD :\n%s", json.dumps(data, indent=2, default=str))
        return

    if isinstance(data, list):
        log.info("   RESULT  : list — %d items", len(data))
        if data and isinstance(data[0], dict):
            # Log keys of first item as a schema hint
            log.info("   SCHEMA  : %s", list(data[0].keys())[:8])
    elif isinstance(data, dict):
        # For get_switch_ports: log the summary sub-dict, not the whole thing
        if "summary" in data:
            log.info("   RESULT  : %s", json.dumps(data["summary"], default=str))
        else:
            log.info("   RESULT  : dict — keys: %s", list(data.keys())[:10])

    if log_full:
        log.info("   FULL PAYLOAD:\n%s", json.dumps(data, indent=2, default=str))


# ─── Response normaliser ──────────────────────────────────────────────────────
def wrap(data: dict | list, key: str = "items") -> dict:
    """Ensure every tool returns a dict. Wraps lists as {key: [...], count: N}."""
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


def post(path: str, base: str = None, body: dict = None,
         params: dict = None, tool_name: str = "") -> dict | list:
    return _request("POST", f"{base or BASE_NDFC}{path}",
                    params=params, body=body, tool_name=tool_name)


# ══════════════════════════════════════════════════════════════════════════════
# NX-API — direct switch call (http://{switch_ip}/ins)
# Different from NDFC REST — talks directly to the switch
# Requires: feature nxapi on the switch + NDFC_PASSWORD in .env
# ══════════════════════════════════════════════════════════════════════════════

def _nxapi_call(switch_ip: str, command: str,
                cmd_type: str = "cli_show_ascii") -> dict:
    """
    Internal: POST ins_api JSON-RPC directly to a switch management IP.
    Auth: basic auth with SWITCH_USERNAME (or ND_USERNAME fallback) + SWITCH_PASSWORD.
    """
    if not SWITCH_PASSWORD:
        return {
            "error": "SWITCH_PASSWORD not set in .env — required for NX-API direct switch calls",
            "hint":  "Add SWITCH_PASSWORD=<your-switch-password> to .env",
            "switch": switch_ip, "command": command,
        }
    sw_user = SWITCH_USERNAME or ND_USERNAME  # switch user fallback to NDFC user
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
    log.info("   NX-API  : https://%s → %s", switch_ip, command)
    try:
        with httpx.Client(verify=False, timeout=15) as c:
            resp = c.post(
                f"https://{switch_ip}/ins",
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
        # Extract just the text body — not the full JSON wrapper
        body = out.get("body", "") if isinstance(out, dict) else str(out)
        code = out.get("code", "") if isinstance(out, dict) else ""
        msg  = out.get("msg",  "") if isinstance(out, dict) else ""
        if code != "200":
            return {"error": f"NX-API error {code}: {msg}",
                    "switch": switch_ip, "command": command}
        return {"switch": switch_ip, "command": command, "output": body}
    except Exception as exc:
        return {"error": str(exc), "switch": switch_ip, "command": command}


# ══════════════════════════════════════════════════════════════════════════════
# PORT CLASSIFICATION HELPERS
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
        "free":      ("free",     True,  "No policy assigned — port is available to provision"),
        "host":      ("in_use",   False, f"Already configured as host port (policy: {port.get('policy')})"),
        "fabric":    ("blocked",  False, f"Fabric infrastructure port ({port.get('policy') or port.get('ifType')}) — DO NOT MODIFY"),
        "pc_member": ("blocked",  False, f"Member of port-channel {port.get('portChannel')} — configure the PC instead"),
        "vlan":      ("blocked",  False, "SVI / VLAN interface — not a physical port"),
        "unknown":   ("warn",     False, f"Unrecognised policy '{port.get('policy')}' — manual review needed"),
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
            "Choose policy: 'int_access_host' for access, 'int_trunk_host' for trunk",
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
    Fetch all ports for a switch using the NDFC interface endpoint.

    Step A — /lan-fabric/rest/interface?serialNumber=X
      Returns ports GROUPED BY POLICY. Each group has:
        - policy name (e.g. 'int_trunk_host', 'int_fabric_num', '')
        - list of interfaces with nvPairs (ADMIN_STATE, DESC, VLAN, SPEED, etc.)
      Ports with NO policy are returned in a group with policy="".
      This is the single source of truth — we use it directly.

    Note: /manage/fabrics/{fabric}/interfacesOverview returns only SUMMARY COUNTS
    (e.g. physical:195, loopback:7) — NOT individual port rows. We do NOT use it.
    """
    used_endpoints = []

    def norm_admin(val: str) -> str:
        v = (val or "").lower().strip()
        return "up"   if v in ("true",  "up")   else                "down" if v in ("false", "down", "administratively down", "admin down") else                v or "unknown"

    grouped = get("/lan-fabric/rest/interface",
                  params={"serialNumber": serial_number},
                  tool_name="_fetch_ports[policy-grouped]")

    if not isinstance(grouped, list):
        log.warning("   FETCH   : interface endpoint returned non-list: %s", type(grouped))
        return [], "none"

    used_endpoints.append("ndfc/interface")
    ports: list[dict] = []

    for group in grouped:
        policy_name = group.get("policy", "")   # "" = no policy = free port
        for iface in group.get("interfaces", []):
            nv   = iface.get("nvPairs") or {}
            name = (iface.get("ifName") or nv.get("INTF_NAME", "")).strip()
            if not name:
                continue

            # Determine interface type from name (NDFC doesn't always set ifType)
            nl = name.lower()
            if   nl.startswith("loopback"):     iftype = "loopback"
            elif nl.startswith("nve"):           iftype = "nve"
            elif nl.startswith("vlan"):          iftype = "svi"
            elif nl.startswith("port-channel") or nl.startswith("po"): iftype = "port-channel"
            elif nl.startswith("mgmt"):          iftype = "mgmt"
            elif nl.startswith("ethernet"):      iftype = "ethernet"
            else:                                iftype = ""

            ports.append({
                "ifName":      name,
                "ifType":      iftype,
                "adminState":  norm_admin(nv.get("ADMIN_STATE", "")),
                "operState":   "unknown",   # not available from this endpoint
                "speed":       nv.get("SPEED", ""),
                "description": nv.get("DESC", ""),
                "policy":      policy_name,
                "vlan":        nv.get("ACCESS_VLAN", nv.get("VLAN", "")),
                "portChannel": "",
                "isConfigured": bool(policy_name),
            })

    log.info("   FETCH   : %d total ports from %d policy groups",
             len(ports), len(grouped))

    # Deduplicate by ifName (keep first occurrence)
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
    """List all fabrics — name, type, status."""
    return wrap(get("/fabricsSummaryBrief", base=BASE_MANAGE,
               tool_name="get_fabrics"), key="fabrics")


@mcp.tool()
def get_fabric_detail(fabric_name: str) -> dict:
    """
    Full configuration detail for one fabric.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    return get(f"/fabrics/{fabric_name}", base=BASE_MANAGE,
               tool_name="get_fabric_detail")


@mcp.tool()
def get_fabric_summary(fabric_name: str) -> dict:
    """
    Health summary — switch count, operStatus, pending changes.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    return get(f"/fabrics/{fabric_name}/summary", base=BASE_MANAGE,
               tool_name="get_fabric_summary")


# ══════════════════════════════════════════════════════════════════════════════
# SWITCHES (READ)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_switches(fabric_name: str) -> dict:
    """
    List all switches in a fabric — IP, role, model, serial, health.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
    """
    return wrap(get(f"/fabrics/{fabric_name}/switches", base=BASE_MANAGE,
               tool_name="get_switches"), key="switches")


@mcp.tool()
def get_switch_detail(fabric_name: str, switch_id: str) -> dict:
    """
    Full detail for one switch.

    Args:
        fabric_name: Fabric name
        switch_id:   Switch serial number or ID
    """
    return get(f"/fabrics/{fabric_name}/switches/{switch_id}", base=BASE_MANAGE,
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

    # Compact port list for LLM — only essential fields per port
    # Full nvPairs detail is intentionally stripped to keep context window small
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
        "available_ports": available,   # free ports — safe to provision
        "ports":           compact_ports,  # all ports (compact)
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
        if nl.startswith("ethernet"):  return "Ethernet" + n[len("ethernet"):]
        if n[0].isdigit():             return f"Ethernet{n}"
        if nl.startswith("e") and "/" in n: return f"Ethernet{n[1:]}"
        return n

    search = normalise(port_name).lower()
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
def get_interfaces(fabric_name: str, serial_number: str = "") -> dict:
    """
    Interface overview for a fabric or a specific switch.

    Args:
        fabric_name:   Fabric name
        serial_number: Filter to one switch (optional)
    """
    if serial_number:
        return wrap(get("/lan-fabric/rest/interface",
                   params={"serialNumber": serial_number},
                   tool_name="get_interfaces[switch]"), key="interfaces")
    return wrap(get(f"/fabrics/{fabric_name}/interfacesOverview",
               base=BASE_MANAGE, tool_name="get_interfaces[fabric]"), key="interfaces")


@mcp.tool()
def provision_interface(serial_number: str, interface_name: str,
                        interface_type: str, policy: str,
                        admin_state: bool = True,
                        description: str = "") -> dict:
    """
    Stage an interface config. Call deploy_interface after to push to device.

    Args:
        serial_number:  Switch serial number
        interface_name: Interface name (e.g. 'Ethernet1/1')
        interface_type: INTERFACE_ETHERNET | INTERFACE_LOOPBACK |
                        INTERFACE_PORT_CHANNEL | INTERFACE_VLAN
        policy:         Policy template (e.g. 'int_access_host', 'int_trunk_host')
        admin_state:    True = admin up (default)
        description:    Interface description
    """
    body = {
        "policy":        policy,
        "interfaceType": interface_type,
        "interfaces": [{
            "serialNumber": serial_number,
            "ifName":       interface_name,
            "nvPairs": {
                "ADMIN_STATE": "true" if admin_state else "false",
                "DESC":        description,
            },
        }],
    }
    return post("/lan-fabric/rest/interface", body=body,
                tool_name="provision_interface")


@mcp.tool()
def deploy_interface(serial_number: str, interface_name: str) -> dict:
    """
    Push staged interface config to the device.

    Args:
        serial_number:  Switch serial number
        interface_name: Interface name (e.g. 'Ethernet1/1')
    """
    body = {"serialNumber": serial_number, "ifName": interface_name}
    return post("/lan-fabric/rest/interface/deploy", body=body,
                tool_name="deploy_interface")


# ══════════════════════════════════════════════════════════════════════════════
# FREEFORM CONFIG — push raw NX-OS config via NDFC policy engine
# Goes through NDFC (no switch password needed)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def apply_freeform(fabric_name: str, serial_number: str,
                   config_text: str, description: str = "") -> dict:
    """
    Push raw NX-OS configuration to a switch via NDFC's switch_freeform policy.
    Goes through NDFC — no switch password needed, unlike exec_nxapi.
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
def deploy_config(fabric_name: str,
                  serial_numbers: list[str] = None) -> dict:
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
# Requires: 'feature nxapi' on the switch + NDFC_PASSWORD in .env
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def exec_nxapi(switch_ip: str, command: str,
               cmd_type: str = "cli_show_ascii") -> dict:
    """
    Run any NX-OS command directly on a switch via NX-API JSON-RPC.
    Connects directly to the switch management IP — bypasses NDFC.
    Requires: 'feature nxapi' on switch + SWITCH_PASSWORD in .env.
    Optionally set SWITCH_USERNAME (defaults to NDFC_USERNAME).

    Common commands:
      show version
      show ip arp vrf <VRF>
      show bgp summary
      show nve peers
      show interface status
      show ip route vrf <VRF>
      show mac address-table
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
# VRFs (READ)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_vrfs(fabric_name: str) -> dict:
    """
    List all VRFs in a fabric — VNI, VLAN, status.

    Args:
        fabric_name: Fabric name
    """
    return wrap(get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs",
               tool_name="get_vrfs"), key="vrfs")


@mcp.tool()
def get_vrf_attachments(fabric_name: str, vrf_name: str = "") -> dict:
    """
    Show which switches VRFs are deployed to in a fabric.

    Args:
        fabric_name: Fabric name (e.g. 'site1')
        vrf_name:    Filter to one VRF name (optional)
    """
    return get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs/attachments",
               tool_name="get_vrf_attachments")


# ══════════════════════════════════════════════════════════════════════════════
# VRFs (WRITE)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def create_vrf(fabric_name: str, vrf_name: str, vrf_id: int,
               vlan_id: int = 0, description: str = "") -> dict:
    """
    Create a VRF using Default_VRF_Universal template.

    Args:
        fabric_name: Fabric to create the VRF in
        vrf_name:    VRF name
        vrf_id:      L3 VNI / segment ID (e.g. 50001)
        vlan_id:     VLAN ID (0 = auto-assign)
        description: Optional description
    """
    body = {
        "fabric":               fabric_name,
        "vrfName":              vrf_name,
        "vrfId":                vrf_id,
        "vrfTemplate":          "Default_VRF_Universal",
        "vrfExtensionTemplate": "Default_VRF_Extension_Universal",
        "vrfTemplateConfig": {
            "vrfName":        vrf_name,
            "vrfSegmentId":   vrf_id,
            "vrfDescription": description,
            "vrfVlanId":      vlan_id,
            "vrfVlanName":    vrf_name,
        },
    }
    return post(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs",
                body=body, tool_name="create_vrf")


@mcp.tool()
def attach_vrf(fabric_name: str, vrf_name: str,
               serial_numbers: list[str], vlan_id: int) -> dict:
    """
    Attach a VRF to one or more switches.

    Args:
        fabric_name:    Fabric name
        vrf_name:       VRF to attach
        serial_numbers: List of switch serial numbers
        vlan_id:        VLAN ID for the VRF
    """
    body = [{
        "vrfName": vrf_name,
        "lanAttachList": [
            {"fabric": fabric_name, "vrfName": vrf_name,
             "serialNumber": sn, "vlan": vlan_id,
             "freeformConfig": "", "deployment": True,
             "extensionValues": "", "instanceValues": "", "isAttached": True}
            for sn in serial_numbers
        ],
    }]
    return post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs/attachments",
        body=body, tool_name="attach_vrf")


@mcp.tool()
def deploy_vrf(fabric_name: str, vrf_names: list[str]) -> dict:
    """
    Push VRF config to devices and make it live.

    Args:
        fabric_name: Fabric name
        vrf_names:   List of VRF names to deploy
    """
    return post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs/deployments",
        body={"vrfNames": vrf_names}, tool_name="deploy_vrf")


# ══════════════════════════════════════════════════════════════════════════════
# NETWORKS (READ)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_networks(fabric_name: str) -> dict:
    """
    List all networks — VLAN, VNI, VRF, gateway, status.

    Args:
        fabric_name: Fabric name
    """
    return wrap(get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks",
               tool_name="get_networks"), key="networks")


@mcp.tool()
def get_network_attachments(fabric_name: str, network_name: str = "") -> dict:
    """
    Show which leafs networks are deployed to in a fabric.

    Args:
        fabric_name:  Fabric name (e.g. 'site1')
        network_name: Filter to one network name (optional)
    """
    return get(f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks/attachments",
               tool_name="get_network_attachments")


# ══════════════════════════════════════════════════════════════════════════════
# NETWORKS (WRITE)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def create_network(fabric_name: str, network_name: str, network_id: int,
                   vlan_id: int, vrf_name: str,
                   gw_ip: str = "", description: str = "") -> dict:
    """
    Create an L2 or L3 network with anycast gateway.

    Args:
        fabric_name:  Fabric name
        network_name: Network name
        network_id:   L2 VNI (e.g. 30001)
        vlan_id:      VLAN ID
        vrf_name:     VRF to attach to
        gw_ip:        Gateway IP/prefix e.g. '192.168.1.1/24' (omit for L2 only)
        description:  Optional description
    """
    body = {
        "fabric":                   fabric_name,
        "networkName":              network_name,
        "networkId":                network_id,
        "networkTemplate":          "Default_Network_Universal",
        "networkExtensionTemplate": "Default_Network_Extension_Universal",
        "vrf":                      vrf_name,
        "networkTemplateConfig": json.dumps({
            "networkName":      network_name,
            "segmentId":        network_id,
            "vlanId":           vlan_id,
            "gatewayIpAddress": gw_ip,
            "vrf":              vrf_name,
            "isLayer2Only":     not bool(gw_ip),
            "nveId":            1,
        }),
    }
    return post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks",
        body=body, tool_name="create_network")


@mcp.tool()
def attach_network(fabric_name: str, network_name: str,
                   serial_numbers: list[str], vlan_id: int) -> dict:
    """
    Attach a network to one or more switches.

    Args:
        fabric_name:    Fabric name
        network_name:   Network to attach
        serial_numbers: List of switch serial numbers
        vlan_id:        VLAN ID on those switches
    """
    body = [{
        "networkName": network_name,
        "lanAttachList": [
            {"fabric": fabric_name, "networkName": network_name,
             "serialNumber": sn, "vlan": vlan_id,
             "freeformConfig": "", "deployment": True,
             "extensionValues": "", "instanceValues": "", "isAttached": True}
            for sn in serial_numbers
        ],
    }]
    return post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks/attachments",
        body=body, tool_name="attach_network")


@mcp.tool()
def deploy_network(fabric_name: str, network_names: list[str]) -> dict:
    """
    Push network config to devices and make it live.

    Args:
        fabric_name:   Fabric name
        network_names: List of network names to deploy
    """
    return post(
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks/deployments",
        body={"networkNames": network_names}, tool_name="deploy_network")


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
    switches = get(f"/fabrics/{fabric_name}/switches",
                   base=BASE_MANAGE, tool_name="get_topology[switches]")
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
    params = {"fabricName": fabric_name} if fabric_name else {}
    return wrap(get("/auditRecords", base=BASE_MANAGE,
               params=params, tool_name="get_events"), key="events")


# ══════════════════════════════════════════════════════════════════════════════
# TROUBLESHOOT WIZARD
# Steps 1-3: NDFC REST API (always available)
# Steps 4-6: NX-API direct (needs switch_ip + NDFC_PASSWORD)
# Step  7:   NDFC Analyze API (always available)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def troubleshoot_wizard(fabric_name: str, serial_number: str,
                        switch_ip: str = "", host_ip: str = "",
                        vrf_name: str = "default") -> dict:
    """
    7-step holistic health check for a switch.

    Steps 1-3 (NDFC REST — always work):
      1. Config diff       — deployed vs running config
      2. Switch sync       — NDFC sync status and health
      3. Interface list    — all interfaces and their state

    Steps 4-6 (NX-API direct — needs switch_ip + NDFC_PASSWORD in .env):
      4. NVE peers         — VXLAN VTEP peer state
      5. ARP table         — IP-to-MAC in the VRF
      6. Route table       — routing table (or specific host route)

    Step 7 (NDFC Analyze — always works):
      7. Active alarms     — anomalies for this fabric

    Args:
        fabric_name:   Fabric the switch belongs to
        serial_number: Switch serial number
        switch_ip:     Switch management IP for NX-API steps (optional)
        host_ip:       Host IP to check in ARP/routes (optional)
        vrf_name:      VRF for ARP/route checks (default: 'default')
    """
    log.info("─" * 50)
    log.info(">> TOOL    : troubleshoot_wizard")
    log.info("   fabric=%s  serial=%s  ip=%s  host=%s  vrf=%s",
             fabric_name, serial_number, switch_ip or "n/a",
             host_ip or "n/a", vrf_name)

    results = {}

    # Step 1 — Config diff
    results["1_config_diff"] = get(
        f"/fabrics/{fabric_name}/switches/{serial_number}/diff",
        base=BASE_MANAGE, tool_name="troubleshoot[1_config_diff]"
    )

    # Step 2 — Switch detail
    results["2_switch_detail"] = get(
        f"/fabrics/{fabric_name}/switches/{serial_number}",
        base=BASE_MANAGE, tool_name="troubleshoot[2_switch_detail]"
    )

    # Step 3 — Interfaces
    results["3_interfaces"] = wrap(
        get("/lan-fabric/rest/interface",
            params={"serialNumber": serial_number},
            tool_name="troubleshoot[3_interfaces]"),
        key="interfaces"
    )

    # Steps 4-6 — NX-API (only if switch_ip provided)
    if switch_ip:
        results["4_nve_peers"] = _nxapi_call(switch_ip, "show nve peers")
        results["5_arp"]       = _nxapi_call(switch_ip,
                                              f"show ip arp vrf {vrf_name}")
        if host_ip and "output" in results["5_arp"]:
            found = host_ip in str(results["5_arp"]["output"])
            results["5_arp"]["host_check"] = (
                f"Host {host_ip} {'FOUND ✓' if found else 'NOT FOUND ✗'} in ARP table"
            )
        route_cmd = (f"show ip route {host_ip} vrf {vrf_name}"
                     if host_ip else f"show ip route summary vrf {vrf_name}")
        results["6_routes"] = _nxapi_call(switch_ip, route_cmd)
    else:
        skip = {"skipped": "switch_ip not provided — add switch_ip to enable NX-API steps"}
        results["4_nve_peers"] = skip
        results["5_arp"]       = skip
        results["6_routes"]    = skip

    # Step 7 — Active alarms
    results["7_alarms"] = wrap(
        get("/anomalies/details", base=BASE_ANALYZE,
            params={"fabricName": fabric_name},
            tool_name="troubleshoot[7_alarms]"),
        key="alarms"
    )

    steps_ok = sum(1 for v in results.values()
                   if isinstance(v, dict)
                   and "error"   not in v
                   and "skipped" not in v)
    results["_summary"] = {
        "fabric":        fabric_name,
        "serial_number": serial_number,
        "switch_ip":     switch_ip or "not provided",
        "host_ip":       host_ip   or "not checked",
        "vrf":           vrf_name,
        "steps_ok":      steps_ok,
        "steps_total":   len(results) - 1,
        "nxapi_steps":   "completed" if switch_ip else "skipped — provide switch_ip to enable",
    }

    log.info("   RESULT  : %d/%d steps ok", steps_ok, len(results) - 1)
    log_result("troubleshoot_wizard", results)
    return results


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
        path:   API path (e.g. '/lan-fabric/rest/control/fabrics')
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