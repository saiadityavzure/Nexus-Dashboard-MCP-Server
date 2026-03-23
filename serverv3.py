"""
NDFC MCP Server — v4
Nexus Dashboard 4.1.1g | On-prem @ https://10.212.212.80
Auth: X-Nd-Apikey + X-Nd-Username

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
NDFC_HOST   = os.getenv("NDFC_HOST",     "https://10.212.212.80")
API_KEY     = os.getenv("NDFC_API_KEY",  "")
ND_USERNAME = os.getenv("NDFC_USERNAME", "admin")
VERIFY_SSL  = os.getenv("NDFC_VERIFY_SSL", "false").lower() == "true"

BASE_MANAGE  = f"{NDFC_HOST}/api/v1/manage"
BASE_NDFC    = f"{NDFC_HOST}/appcenter/cisco/ndfc/api/v1"
BASE_ANALYZE = f"{NDFC_HOST}/api/v1/analyze"

log.info("=" * 60)
log.info("NDFC MCP Server v4 starting")
log.info("Host       : %s", NDFC_HOST)
log.info("ND user    : %s", ND_USERNAME)
log.info("API key    : %s...%s", API_KEY[:6], API_KEY[-4:] if len(API_KEY) > 10 else "")
log.info("Log file   : %s", os.path.abspath(LOG_FILE))
log.info("=" * 60)


# ─── Result logger ────────────────────────────────────────────────────────────
def log_result(tool_name: str, data: dict | list) -> None:
    if isinstance(data, dict) and "error" in data:
        log.warning("   RESULT  : ERROR — %s", data.get("error", ""))
        log.warning("   LLM PAYLOAD:\n%s", json.dumps(data, indent=2, default=str))
        return
    payload = json.dumps(data, indent=2, default=str)
    if isinstance(data, list):
        log.info("   RESULT  : %d item(s) — exact LLM payload below:", len(data))
    else:
        log.info("   RESULT  : dict — exact LLM payload below:")
    log.info("   LLM PAYLOAD:\n%s", payload)


# ─── Response normaliser ──────────────────────────────────────────────────────
def wrap(data: dict | list, key: str = "items") -> dict:
    if isinstance(data, list):
        return {key: data, "count": len(data)}
    return data


# ─── HTTP core ────────────────────────────────────────────────────────────────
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
# PORT CLASSIFICATION HELPERS
# Shared logic used by both get_switch_ports and check_port_availability
# ══════════════════════════════════════════════════════════════════════════════

# Policy prefixes that indicate the port is a fabric internal link — never touch
FABRIC_POLICIES = {
    "int_fabric_num",       # numbered fabric link (spine uplink)
    "int_fabric_ipv6_num",  # IPv6 numbered fabric link
    "int_fabric_unnum",     # unnumbered fabric link
    "int_vpc_peer_link",    # vPC peer-link — critical, never touch
    "int_vpc_peer_keep",    # vPC peer-keepalive
    "int_fabric_loopback",  # fabric loopback (routing/NVE)
    "int_nve",              # NVE / VXLAN tunnel interface
    "int_mgmt",             # management interface
}

# Policy prefixes that mean the port is already assigned to a host
HOST_POLICIES = {
    "int_access_host",  # access port to a host
    "int_trunk_host",   # trunk port to a host
    "int_routed_host",  # routed (L3) port to a host
    "int_l3_port",      # generic L3 port
}


def _classify_port_role(port: dict) -> str:
    """
    Returns one of:
      fabric    — spine uplink, vPC peer-link, NVE, loopback, mgmt
      host      — already configured as a host-facing port
      pc_member — member of a port-channel (configure the PC, not this port)
      vlan      — SVI / Vlan interface
      free      — no policy, safe to provision
      unknown   — has a policy we don't recognise
    """
    name   = port.get("ifName", "")
    policy = port.get("policy", "").lower()
    iftype = port.get("ifType", "").upper()

    # Interface-type based classification first
    if "LOOPBACK" in iftype or name.startswith("Loopback"):
        return "fabric"
    if "VLAN" in iftype or name.startswith("Vlan"):
        return "vlan"
    if "NVE" in iftype or name.lower().startswith("nve"):
        return "fabric"
    if name.startswith("mgmt"):
        return "fabric"

    # Port-channel member check
    if port.get("portChannel"):
        return "pc_member"

    # Policy-prefix based classification
    if policy:
        for prefix in FABRIC_POLICIES:
            if policy.startswith(prefix):
                return "fabric"
        for prefix in HOST_POLICIES:
            if policy.startswith(prefix):
                return "host"
        # Has a policy but doesn't match known prefixes
        return "unknown"

    # No policy at all — free
    return "free"


def _port_verdict(port: dict) -> dict:
    """
    Returns a full verdict dict for a single port.
    This is the core safety decision used by check_port_availability.
    """
    role = _classify_port_role(port)

    VERDICTS = {
        "free": (
            "free",
            True,
            f"No policy assigned — port is available to provision"
        ),
        "host": (
            "in_use",
            False,
            f"Already configured as a host port (policy: {port.get('policy')}) — "
            f"de-provision existing config before reusing"
        ),
        "fabric": (
            "blocked",
            False,
            f"Fabric infrastructure port (policy: {port.get('policy') or port.get('ifType')}) — "
            f"do NOT modify, this is a spine uplink / vPC / NVE / management interface"
        ),
        "pc_member": (
            "blocked",
            False,
            f"Member of port-channel {port.get('portChannel')} — "
            f"configure the port-channel instead of this individual port"
        ),
        "vlan": (
            "blocked",
            False,
            f"SVI / VLAN interface — not a physical switchport, cannot provision as host port"
        ),
        "unknown": (
            "warn",
            False,
            f"Has an unrecognised policy '{port.get('policy')}' — "
            f"manual review recommended before proceeding"
        ),
    }

    verdict_key, safe, reason = VERDICTS.get(role, ("warn", False, "Unknown port state"))

    return {
        "ifName":           port.get("ifName"),
        "ifType":           port.get("ifType"),
        "role":             role,
        "verdict":          verdict_key,       # free | in_use | blocked | warn
        "safe_to_provision": safe,
        "reason":           reason,
        "adminState":       port.get("adminState"),
        "operState":        port.get("operState"),
        "current_policy":   port.get("policy"),
        "vlan":             port.get("vlan"),
        "portChannel":      port.get("portChannel"),
        "overlayNetwork":   port.get("overlayNetwork"),
        "description":      port.get("description"),
    }


def _fetch_and_normalise_ports(fabric_name: str, serial_number: str) -> tuple[list[dict], str]:
    """
    Two-step fetch strategy that mirrors what the NDFC UI shows.

    Step A — /lan-fabric/rest/interface?serialNumber=X  (grouped by policy)
             Returns ONLY ports that have an NDFC policy assigned.
             Source of truth for: policy name, nvPairs config (VLAN, speed, desc,
             ADMIN_STATE as "true"/"false").

    Step B — /api/v1/manage/fabrics/{fabric}/interfacesOverview
             Returns ALL interfaces visible in the NDFC UI for the whole fabric,
             including ports with NO policy (truly free ones).
             Source of truth for: live adminStatus, operStatus, reason, syncStatus.
             Must be filtered to serial_number since it covers the whole fabric.

    Merge: Step B supplies the complete port list. Step A enriches each port with
    its policy name. Ports in Step B but NOT in Step A have no policy → free.
    """
    used_endpoints = []

    # ── Step A: grouped policy endpoint ──────────────────────────────────────
    # Build maps: ifName → policy, VLAN, desc, speed, ADMIN_STATE (nvPairs)
    policy_map:    dict[str, str] = {}
    vlan_map:      dict[str, str] = {}
    desc_map:      dict[str, str] = {}
    speed_map:     dict[str, str] = {}
    admin_nv_map:  dict[str, str] = {}   # "true" / "false" strings

    grouped = get(
        "/lan-fabric/rest/interface",
        params={"serialNumber": serial_number},
        tool_name="_fetch_ports[grouped-policy]",
    )
    if isinstance(grouped, list):
        used_endpoints.append("interface/grouped")
        for group in grouped:
            policy_name = group.get("policy", "")
            for iface in group.get("interfaces", []):
                nv   = iface.get("nvPairs") or {}
                name = (iface.get("ifName") or nv.get("INTF_NAME", "")).strip()
                if not name:
                    continue
                policy_map[name]  = policy_name
                vlan_map[name]    = nv.get("ACCESS_VLAN", nv.get("VLAN", ""))
                desc_map[name]    = nv.get("DESC", "")
                speed_map[name]   = nv.get("SPEED", "")
                admin_nv_map[name] = nv.get("ADMIN_STATE", "")
    log.info("   STEP-A  : %d ports have a policy assigned", len(policy_map))

    # ── Step B: interfacesOverview — every interface + live state ─────────────
    overview_raw = get(
        f"/fabrics/{fabric_name}/interfacesOverview",
        base=BASE_MANAGE,
        tool_name="_fetch_ports[overview]",
    )
    overview_all: list[dict] = []
    if isinstance(overview_raw, list):
        overview_all = overview_raw
        used_endpoints.append("manage/interfacesOverview")
    elif isinstance(overview_raw, dict) and not overview_raw.get("error"):
        overview_all = (
            overview_raw.get("interfaces")
            or overview_raw.get("items")
            or []
        )
        if overview_all:
            used_endpoints.append("manage/interfacesOverview")

    # Filter to this switch only (overview covers all switches in the fabric).
    # NDFC uses different field names across versions — check every known one.
    # If NONE of the rows have a serial field that matches, fall back to
    # unfiltered (single-switch fabric) rather than silently returning zero rows.
    SERIAL_FIELDS = (
        "serialNumber", "switchId", "switchSerialNumber",
        "sn", "serial", "switchSerial", "deviceSerial", "swSerial",
    )

    def _row_matches_serial(row: dict) -> bool:
        return any(row.get(f) == serial_number for f in SERIAL_FIELDS)

    overview_items = [i for i in overview_all if _row_matches_serial(i)]

    if not overview_items and overview_all:
        # No rows matched any known serial field.
        # Log a warning and use ALL rows — better than silently losing everything.
        # This can happen if NDFC uses an undocumented field name.
        log.warning(
            "   STEP-B  : serial filter matched 0/%d rows — "
            "serial field name unknown in this NDFC version. "
            "Using all %d rows (may include other switches).",
            len(overview_all), len(overview_all),
        )
        overview_items = overview_all
    log.info("   STEP-B  : %d total overview rows, %d for serial=%s",
             len(overview_all), len(overview_items), serial_number)

    # ── State normalisation helpers ───────────────────────────────────────────
    def norm_admin(val: str) -> str:
        v = (val or "").lower().strip()
        if v in ("true", "up"):              return "up"
        if v in ("false", "down"):           return "down"
        if v in ("administratively down",
                 "admin down"):              return "down"
        return v or "unknown"

    def norm_oper(val: str) -> str:
        v = (val or "").lower().strip()
        if v in ("up", "connected"):         return "up"
        if v in ("down", "notconnect",
                 "administratively down",
                 "err-disabled", "sfpabsent"): return "down"
        return v or "unknown"

    # ── Build port list ───────────────────────────────────────────────────────
    ports: list[dict] = []

    if overview_items:
        # Happy path: overview gave us the full picture
        for item in overview_items:
            name = (
                item.get("ifName") or item.get("interfaceName")
                or item.get("name", "")
            ).strip()
            if not name:
                continue

            policy = policy_map.get(name, "")   # "" = no policy = free

            # adminState: prefer live overview field, fall back to nvPairs "true"/"false"
            admin_raw = (
                item.get("adminStatus") or item.get("adminState")
                or item.get("admin_state") or admin_nv_map.get(name, "")
            )
            oper_raw = (
                item.get("operStatus") or item.get("operationalStatus")
                or item.get("operState") or item.get("oper_state") or ""
            )

            ports.append({
                "ifName":         name,
                "ifType":         (item.get("interfaceType") or item.get("ifType")
                                   or item.get("type", "")),
                "adminState":     norm_admin(admin_raw),
                "operState":      norm_oper(oper_raw),
                "speed":          str(item.get("speed") or speed_map.get(name, "")),
                "description":    (item.get("description") or desc_map.get(name, "")),
                "policy":         policy,
                "vlan":           str(item.get("vlan") or vlan_map.get(name, "")),
                "portChannel":    item.get("memberOf", ""),
                "reason":         (item.get("reason") or item.get("statusReason", "")).strip(),
                "overlayNetwork": (item.get("overlayNetwork") or "").strip(),
                "syncStatus":     (item.get("syncStatus") or item.get("complianceStatus", "")).strip(),
                "isConfigured":   bool(policy),
            })
    else:
        # Fallback: overview not available — Step A only.
        # Free ports (no policy) are invisible in this mode.
        log.warning("   STEP-B  : overview returned no rows for serial=%s — "
                    "falling back to grouped-only. Free ports will be MISSING.",
                    serial_number)
        for name, policy in policy_map.items():
            ports.append({
                "ifName":         name,
                "ifType":         "",
                "adminState":     norm_admin(admin_nv_map.get(name, "")),
                "operState":      "unknown",
                "speed":          speed_map.get(name, ""),
                "description":    desc_map.get(name, ""),
                "policy":         policy,
                "vlan":           vlan_map.get(name, ""),
                "portChannel":    "",
                "reason":         "",
                "overlayNetwork": "",
                "syncStatus":     "",
                "isConfigured":   True,
            })

    # Drop nameless rows, deduplicate by ifName (keep first)
    ports = [p for p in ports if p["ifName"]]
    seen, deduped = set(), []
    for p in ports:
        if p["ifName"] not in seen:
            seen.add(p["ifName"])
            deduped.append(p)

    # Sort: mgmt → Ethernet (numeric) → port-channel → Vlan → Loopback → nve → rest
    def sort_key(p):
        n = p["ifName"]
        if n.startswith("mgmt"):
            return (0, 0, 0, n)
        if n.startswith("Ethernet"):
            parts = n.replace("Ethernet", "").split("/")
            try:
                return (1, int(parts[0]), int(parts[1]) if len(parts) > 1 else 0, n)
            except ValueError:
                return (1, 0, 0, n)
        if n.lower().startswith("port-channel") or n.startswith("Po"):
            num = "".join(filter(str.isdigit, n))
            return (2, int(num) if num else 0, 0, n)
        if n.startswith("Vlan"):
            num = "".join(filter(str.isdigit, n))
            return (3, int(num) if num else 0, 0, n)
        if n.lower().startswith("loopback"):
            return (4, 0, 0, n)
        if n.lower().startswith("nve"):
            return (5, 0, 0, n)
        return (9, 0, 0, n)

    deduped.sort(key=sort_key)
    used_endpoint_str = " + ".join(used_endpoints) if used_endpoints else "none"
    return deduped, used_endpoint_str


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
# INTERFACES — GET ALL PORTS  (enhanced with availability classification)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_switch_ports(fabric_name: str, serial_number: str) -> dict:
    """
    List every port on a switch — including availability classification.

    Returns three views of the same data:
      • ports            — ALL interfaces (all 148+), each with role + verdict
      • available_ports  — only ports that are safe to provision right now
      • summary          — counts by role and verdict

    Port roles:
      free      — no policy, ready to use
      host      — already a host port (in_use)
      fabric    — spine uplink / vPC / NVE / mgmt — do NOT touch
      pc_member — member of a port-channel
      vlan      — SVI interface
      unknown   — unrecognised policy, needs manual review

    Args:
        fabric_name:   Fabric the switch belongs to (e.g. 'site1')
        serial_number: Switch serial number (e.g. 'FDO12345ABC')
    """
    log.info("─" * 50)
    log.info(">> TOOL    : get_switch_ports v4")
    log.info("   fabric=%s  serial=%s", fabric_name, serial_number)

    ports, used_endpoint = _fetch_and_normalise_ports(fabric_name, serial_number)

    if not ports:
        return {"error": "All interface endpoints failed or returned no data",
                "serial_number": serial_number, "fabric_name": fabric_name}

    # Attach role + verdict to every port
    classified = []
    for p in ports:
        role    = _classify_port_role(p)
        verdict = _port_verdict(p)
        p["role"]             = role
        p["verdict"]          = verdict["verdict"]
        p["safe_to_provision"] = verdict["safe_to_provision"]
        p["verdict_reason"]   = verdict["reason"]
        classified.append(p)

    # available_ports — only the ones the AI can actually use
    available = [
        {
            "ifName":      p["ifName"],
            "ifType":      p["ifType"],
            "adminState":  p["adminState"],
            "operState":   p["operState"],
            "speed":       p["speed"],
            "description": p["description"],
        }
        for p in classified if p["verdict"] == "free"
    ]

    # Summary counters
    role_counts = {}
    for p in classified:
        role_counts[p["role"]] = role_counts.get(p["role"], 0) + 1

    summary = {
        "total":          len(classified),
        "provisionable":  len(available),          # free and safe
        "in_use":         role_counts.get("host",      0),
        "fabric_blocked": role_counts.get("fabric",    0),
        "pc_members":     role_counts.get("pc_member", 0),
        "vlan_svis":      role_counts.get("vlan",      0),
        "unknown_policy": role_counts.get("unknown",   0),
        "admin_up":       sum(1 for p in classified if p["adminState"] == "up"),
        "oper_up":        sum(1 for p in classified if p["operState"]  == "up"),
        "source_endpoint": used_endpoint,
    }

    result = {
        "serial_number":  serial_number,
        "fabric_name":    fabric_name,
        "ports":          classified,
        "available_ports": available,
        "summary":        summary,
    }

    log.info(
        "   RESULT  : total=%d  provisionable=%d  in_use=%d  fabric_blocked=%d  source=%s",
        summary["total"], summary["provisionable"],
        summary["in_use"], summary["fabric_blocked"], used_endpoint,
    )
    log_result("get_switch_ports", result)
    return result


# ══════════════════════════════════════════════════════════════════════════════
# PORT AVAILABILITY CHECK  (Tool A — safety gate before provisioning)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def check_port_availability(fabric_name: str, serial_number: str,
                            port_name: str) -> dict:
    """
    Safety gate — check whether a specific port can be provisioned.

    Call this BEFORE provision_interface. It returns a clear verdict so the
    AI can decide whether to proceed, warn the user, or block the action.

    Verdicts:
      free     — no policy assigned, safe to provision immediately
      in_use   — already a host port, needs de-provisioning first
      blocked  — fabric infrastructure port (spine uplink / vPC / NVE / mgmt)
                 — must NEVER be modified
      warn     — has an unrecognised policy, manual review recommended

    Args:
        fabric_name:   Fabric the switch belongs to (e.g. 'site1')
        serial_number: Switch serial number (e.g. 'FDO12345ABC')
        port_name:     Exact interface name to check (e.g. 'Ethernet1/10')
    """
    log.info("─" * 50)
    log.info(">> TOOL    : check_port_availability")
    log.info("   fabric=%s  serial=%s  port=%s", fabric_name, serial_number, port_name)

    ports, used_endpoint = _fetch_and_normalise_ports(fabric_name, serial_number)

    if not ports:
        return {
            "error": "Could not retrieve ports from NDFC",
            "serial_number": serial_number,
            "port_name": port_name,
        }

    # Find the requested port — case-insensitive, also handle short forms
    # e.g. "1/10" → "Ethernet1/10", "e1/10" → "Ethernet1/10"
    def normalise_port_name(name: str) -> str:
        """
        Canonicalise user-supplied port names to match NDFC ifName exactly.
        Examples:
          "Ethernet1/64" → "Ethernet1/64"  (already canonical, keep as-is)
          "ethernet1/64" → "Ethernet1/64"  (wrong case)
          "1/64"         → "Ethernet1/64"  (short form, no prefix)
          "e1/64"        → "Ethernet1/64"  (abbreviated)
          "E1/64"        → "Ethernet1/64"  (abbreviated uppercase)
        """
        n = name.strip()
        nl = n.lower()
        # Already full canonical form — just normalise case of the prefix
        if nl.startswith("ethernet"):
            return "Ethernet" + n[len("ethernet"):]
        # Short form: "1/10" or "1/10/1"
        if n[0].isdigit():
            return f"Ethernet{n}"
        # Abbreviated: "e1/10" or "E1/10"
        if nl.startswith("e") and "/" in n:
            return f"Ethernet{n[1:]}"
        # Everything else (port-channel, loopback, etc.) — return as-is
        return n

    search_name = normalise_port_name(port_name).lower()
    matched = next(
        (p for p in ports if p["ifName"].lower() == search_name),
        None
    )

    if matched is None:
        # Port not found — list similar ports to help the user
        similar = [
            p["ifName"] for p in ports
            if search_name.split("/")[-1] in p["ifName"]   # same port number
        ][:5]
        result = {
            "port_name":      port_name,
            "verdict":        "not_found",
            "safe_to_provision": False,
            "reason":         f"Port '{port_name}' not found on this switch.",
            "suggestion":     f"Did you mean one of: {similar}" if similar else
                              "Check the port name and try again.",
            "serial_number":  serial_number,
            "fabric_name":    fabric_name,
        }
        log.warning("   RESULT  : port=%s NOT FOUND  similar=%s", port_name, similar)
        log_result("check_port_availability", result)
        return result

    verdict = _port_verdict(matched)
    result = {
        **verdict,
        "serial_number":   serial_number,
        "fabric_name":     fabric_name,
        "source_endpoint": used_endpoint,
        # Extra context to help the AI explain the situation to the user
        "next_steps": _next_steps(verdict["verdict"], matched),
    }

    log.info(
        "   RESULT  : port=%s  role=%s  verdict=%s  safe=%s",
        port_name, verdict.get("role"), verdict["verdict"], verdict["safe_to_provision"]
    )
    log_result("check_port_availability", result)
    return result


def _next_steps(verdict: str, port: dict) -> list[str]:
    """
    Human-readable next steps based on verdict.
    Gives the AI concrete instructions to relay to the user.
    """
    if verdict == "free":
        return [
            f"Port {port['ifName']} is free — proceed with provision_interface()",
            "Choose a policy: 'int_access_host' for access port, 'int_trunk_host' for trunk",
            "After provisioning, call deploy_interface() to push config to the device",
        ]
    if verdict == "in_use":
        return [
            f"Port {port['ifName']} already has policy '{port['policy']}' assigned",
            "To reuse: remove the existing policy first via NDFC UI or API",
            "Do NOT overwrite without confirming with the user — data traffic may be affected",
        ]
    if verdict == "blocked":
        return [
            f"Port {port['ifName']} is a fabric infrastructure interface — DO NOT MODIFY",
            "Modifying this port could bring down spine connectivity or vPC peering",
            "Choose a different port for host connectivity",
        ]
    if verdict == "warn":
        return [
            f"Port {port['ifName']} has policy '{port['policy']}' which is not a standard template",
            "Review the existing configuration manually in NDFC before proceeding",
            "Confirm with the user before making any changes",
        ]
    return []


# ══════════════════════════════════════════════════════════════════════════════
# INTERFACES — ORIGINAL (kept for backward compat)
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
        policy:         Policy template name (e.g. 'int_access_host', 'int_trunk_host')
        admin_state:    True = admin up (default), False = admin down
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
# VRFs (READ)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_vrfs(fabric_name: str) -> dict:
    """
    List all VRFs in a fabric — VNI, VLAN, status.

    Args:
        fabric_name: Fabric name
    """
    return wrap(get("/lan-fabric/rest/control/vrfs",
               params={"fabric": fabric_name}, tool_name="get_vrfs"), key="vrfs")


@mcp.tool()
def get_vrf_attachments(vrf_name: str) -> dict:
    """
    Show which switches a VRF is deployed to.

    Args:
        vrf_name: VRF name (e.g. 'PROD-VRF')
    """
    return get("/lan-fabric/rest/control/vrfs/attachments",
               params={"vrfNames": vrf_name},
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
        vrf_name:    Name for the new VRF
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
    return post(f"/lan-fabric/rest/top-down/v2/fabrics/{fabric_name}/vrfs",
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
             "serialNumber": sn, "vlan": vlan_id, "deployment": True}
            for sn in serial_numbers
        ],
    }]
    return post(
        f"/lan-fabric/rest/top-down/v2/fabrics/{fabric_name}/vrfs/attachments",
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
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/vrfs/deploy",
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
    return wrap(get("/lan-fabric/rest/control/networks",
               params={"fabric": fabric_name}, tool_name="get_networks"), key="networks")


@mcp.tool()
def get_network_attachments(network_name: str) -> dict:
    """
    Show which leafs a network is deployed to.

    Args:
        network_name: Network name
    """
    return get("/lan-fabric/rest/control/networks/attachments",
               params={"networkNames": network_name},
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
        network_name: Name for the new network
        network_id:   L2 VNI (e.g. 30001)
        vlan_id:      VLAN ID
        vrf_name:     VRF to attach this network to
        gw_ip:        Gateway IP/prefix (e.g. '192.168.1.1/24')
        description:  Optional description
    """
    body = {
        "fabric":                   fabric_name,
        "networkName":              network_name,
        "networkId":                network_id,
        "networkTemplate":          "Default_Network_Universal",
        "networkExtensionTemplate": "Default_Network_Extension_Universal",
        "vrf":                      vrf_name,
        "networkTemplateConfig": {
            "networkName":      network_name,
            "segmentId":        network_id,
            "vlanId":           vlan_id,
            "gatewayIpAddress": gw_ip,
            "vrf":              vrf_name,
            "isLayer2Only":     not bool(gw_ip),
            "nveId":            1,
        },
    }
    return post(
        f"/lan-fabric/rest/top-down/v2/fabrics/{fabric_name}/networks",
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
             "serialNumber": sn, "vlan": vlan_id, "deployment": True}
            for sn in serial_numbers
        ],
    }]
    return post(
        f"/lan-fabric/rest/top-down/v2/fabrics/{fabric_name}/networks/attachments",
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
        f"/lan-fabric/rest/top-down/fabrics/{fabric_name}/networks/deploy",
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
        "switches": switches if not isinstance(switches, dict)
                             or "error" not in switches else [],
        "links":    links    if not isinstance(links,    dict)
                             or "error" not in links    else [],
    }
    sw_count = len(result["switches"]) if isinstance(result["switches"], list) else 0
    lk_count = len(result["links"])    if isinstance(result["links"],    list) else 0
    log.info("   RESULT  : fabric=%s  switches=%d  links=%d",
             fabric_name, sw_count, lk_count)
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
    if fabric_name:
        params["fabricName"] = fabric_name
    if severity:
        params["severity"] = severity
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
    base_map = {
        "ndfc":    BASE_NDFC,
        "manage":  BASE_MANAGE,
        "analyze": BASE_ANALYZE,
    }
    base = base_map.get(api.lower(), BASE_NDFC)
    if method.upper() == "POST":
        return wrap(post(path, base=base, body=body, params=params,
                    tool_name="query_ndfc"))
    return wrap(get(path, base=base, params=params, tool_name="query_ndfc"))


# ─── Entry point ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    log.info("Starting MCP server — transport=SSE host=0.0.0.0 port=9002")
    mcp.run(transport="sse", host="0.0.0.0", port=9002)