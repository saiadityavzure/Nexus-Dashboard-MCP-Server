"""
NDFC MCP Server — v3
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
# Full LLM payload is always logged — set NDFC_LOG_LEVEL=WARNING to suppress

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
log.info("NDFC MCP Server v3 starting")
log.info("Host       : %s", NDFC_HOST)
log.info("ND user    : %s", ND_USERNAME)
log.info("API key    : %s...%s", API_KEY[:6], API_KEY[-4:] if len(API_KEY) > 10 else "")
log.info("Log file   : %s", os.path.abspath(LOG_FILE))
log.info("=" * 60)


# ─── Result logger ────────────────────────────────────────────────────────────
def log_result(tool_name: str, data: dict | list) -> None:
    """
    Log the exact JSON that will be returned to the LLM.
    This is byte-for-byte what the MCP framework serialises and sends back.
    """
    if isinstance(data, dict) and "error" in data:
        log.warning("   RESULT  : ERROR — %s", data.get("error", ""))
        log.warning("   LLM PAYLOAD:\n%s", json.dumps(data, indent=2, default=str))
        return

    # Always print the exact payload the LLM will receive
    payload = json.dumps(data, indent=2, default=str)
    if isinstance(data, list):
        log.info("   RESULT  : %d item(s) — exact LLM payload below:", len(data))
    else:
        log.info("   RESULT  : dict — exact LLM payload below:")
    log.info("   LLM PAYLOAD:\n%s", payload)


# ─── Response normaliser ─────────────────────────────────────────────────────
def wrap(data: dict | list, key: str = "items") -> dict:
    """
    Ensure every tool always returns a dict to the LLM.
    If NDFC returns a list, wrap it as {"items": [...], "count": N}.
    If NDFC returns a dict, return it unchanged.
    This prevents fastmcp type-mismatch warnings and gives the LLM
    a consistent shape regardless of which endpoint was called.
    """
    if isinstance(data, list):
        return {key: data, "count": len(data)}
    return data  # already a dict (including error dicts)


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

        # Graceful error handling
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
            return {"error": f"NDFC server error ({resp.status_code})",
                    "detail": detail}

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
        policy:         Policy template name (e.g. 'int_access', 'int_trunk')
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

@mcp.tool()
def get_switch_ports(fabric_name: str, serial_number: str) -> dict:
    """
    List every port on a specific switch with its type, admin state,
    operational state, speed, description, and current policy assignment.

    Useful for answering:
      - "What ports are available on leaf1?"
      - "Which ports are already configured / in use?"
      - "Is Ethernet1/10 free to use?"

    Args:
        fabric_name:   Fabric the switch belongs to (e.g. 'site1')
        serial_number: Switch serial number  (e.g. 'FDO12345ABC')
    """
    log.info("─" * 50)
    log.info(">> TOOL    : get_switch_ports v2")
    log.info("   fabric=%s  serial=%s", fabric_name, serial_number)

    # ── Strategy: try multiple endpoints in order of preference ──────────────
    # The /lan-fabric/rest/interface endpoint returns policy-grouped summaries.
    # The per-switch interface detail endpoint returns one row per interface.

    raw = None
    used_endpoint = ""

    # Endpoint 1: fabricsSummaryBrief-style per-switch interface list (manage API)
    candidate1 = get(
        f"/fabrics/{fabric_name}/switches/{serial_number}/interfaces",
        base=BASE_MANAGE,
        tool_name="get_switch_ports[manage-interfaces]",
    )
    if not (isinstance(candidate1, dict) and "error" in candidate1):
        raw = candidate1
        used_endpoint = "manage/interfaces"

    # Endpoint 2: NDFC control interface list filtered by serialNumber
    if raw is None:
        candidate2 = get(
            "/lan-fabric/rest/control/interfaces",
            params={"serialNumber": serial_number},
            tool_name="get_switch_ports[control-interfaces]",
        )
        if not (isinstance(candidate2, dict) and "error" in candidate2):
            raw = candidate2
            used_endpoint = "control/interfaces"

    # Endpoint 3: original interface endpoint (returns grouped policies — least preferred)
    if raw is None:
        candidate3 = get(
            "/lan-fabric/rest/interface",
            params={"serialNumber": serial_number},
            tool_name="get_switch_ports[interface-fallback]",
        )
        if not (isinstance(candidate3, dict) and "error" in candidate3):
            raw = candidate3
            used_endpoint = "interface (grouped fallback)"

    if raw is None:
        return {"error": "All interface endpoints failed", "serial_number": serial_number}

    log.info("   SOURCE   : %s", used_endpoint)

    # ── Normalise: flatten whatever shape came back ───────────────────────────
    # Different endpoints return different shapes:
    #   manage/interfaces  → list of interface dicts, each with top-level fields
    #   control/interfaces → {"interfaces": [...]} or list
    #   interface          → list with nested "interfaces":[{nvPairs}] per policy group

    items = []

    if isinstance(raw, list):
        for entry in raw:
            # Grouped policy format: one entry has nested interfaces list
            nested = entry.get("interfaces")
            if nested and isinstance(nested, list):
                for iface in nested:
                    iface.setdefault("policy",      entry.get("policy", ""))
                    iface.setdefault("interfaceType", entry.get("interfaceType", ""))
                    items.append(iface)
            else:
                items.append(entry)

    elif isinstance(raw, dict):
        inner = raw.get("interfaces") or raw.get("items") or []
        if isinstance(inner, list):
            for entry in inner:
                nested = entry.get("interfaces")
                if nested and isinstance(nested, list):
                    for iface in nested:
                        iface.setdefault("policy",        entry.get("policy", ""))
                        iface.setdefault("interfaceType",  entry.get("interfaceType", ""))
                        items.append(iface)
                else:
                    items.append(entry)
        else:
            items = [raw]

    # ── Normalise each interface into a consistent shape ──────────────────────
    def norm(iface: dict) -> dict:
        nv = (
            iface.get("nvPairs")
            or (iface.get("interfaces") or [{}])[0].get("nvPairs", {})
            or {}
        )

        # ifName — try every known key
        name = (
            iface.get("ifName")
            or iface.get("name")
            or iface.get("interfaceName")
            or nv.get("INTF_NAME", "")
        ).strip()

        admin = (
            iface.get("adminState")
            or iface.get("admin_state")
            or nv.get("ADMIN_STATE", "")
        ).lower().strip()

        oper = (
            iface.get("operStatus")
            or iface.get("operState")
            or iface.get("oper_state")
            or nv.get("OPER_STATUS", "")
        ).lower().strip()

        # Map NDFC status strings to clean up/down
        STATUS_MAP = {"administratively down": "down", "notconnect": "down",
                      "connected": "up", "admin down": "down"}
        admin = STATUS_MAP.get(admin, admin)
        oper  = STATUS_MAP.get(oper,  oper)

        policy = (
            iface.get("policy")
            or iface.get("ifTemplate")
            or iface.get("templateName")
            or nv.get("POLICY_ID", "")
        ).strip()

        # Reason / sync status from NDFC UI columns
        reason = (
            iface.get("reason")
            or iface.get("statusReason", "")
        ).strip()

        overlay = (
            iface.get("overlayNetwork")
            or iface.get("overlay_network", "")
        ).strip()

        sync = (
            iface.get("syncStatus")
            or iface.get("complianceStatus", "")
        ).strip()

        return {
            "ifName":       name,
            "ifType":       iface.get("interfaceType", iface.get("ifType", "")),
            "adminState":   admin or "unknown",
            "operState":    oper  or "unknown",
            "speed":        str(iface.get("speed", nv.get("SPEED", ""))),
            "description":  iface.get("description", nv.get("DESC", iface.get("desc", ""))),
            "policy":       policy,
            "vlan":         str(iface.get("vlan", nv.get("ACCESS_VLAN", nv.get("VLAN", "")))),
            "portChannel":  iface.get("memberOf", nv.get("MEMBER_OF", "")),
            "reason":       reason,
            "overlayNetwork": overlay,
            "syncStatus":   sync,
            "isConfigured": bool(policy),
        }

    ports = [norm(i) for i in items if i]

    # Drop entries with no ifName (malformed rows)
    ports = [p for p in ports if p["ifName"]]

    # Deduplicate by ifName (keep first occurrence)
    seen = set()
    deduped = []
    for p in ports:
        if p["ifName"] not in seen:
            seen.add(p["ifName"])
            deduped.append(p)
    ports = deduped

    # ── Sort ports ────────────────────────────────────────────────────────────
    def sort_key(p):
        n = p["ifName"]
        if n.startswith("mgmt"):      return (0, 0, 0, n)
        if n.startswith("Ethernet"):
            parts = n.replace("Ethernet", "").split("/")
            try: return (1, int(parts[0]), int(parts[1]) if len(parts)>1 else 0, n)
            except: return (1, 0, 0, n)
        if n.lower().startswith("port-channel") or n.startswith("Po"):
            num = ''.join(filter(str.isdigit, n))
            return (2, int(num) if num else 0, 0, n)
        if n.startswith("Vlan"):
            num = ''.join(filter(str.isdigit, n))
            return (3, int(num) if num else 0, 0, n)
        if n.startswith("Loopback"):  return (4, 0, 0, n)
        if n.startswith("nve"):       return (5, 0, 0, n)
        return (9, 0, 0, n)

    ports.sort(key=sort_key)

    # ── Summary ───────────────────────────────────────────────────────────────
    summary = {
        "total":        len(ports),
        "configured":   sum(1 for p in ports if p["isConfigured"]),
        "unconfigured": sum(1 for p in ports if not p["isConfigured"]),
        "admin_up":     sum(1 for p in ports if p["adminState"] == "up"),
        "admin_down":   sum(1 for p in ports if p["adminState"] == "down"),
        "oper_up":      sum(1 for p in ports if p["operState"]  == "up"),
        "oper_down":    sum(1 for p in ports if p["operState"]  == "down"),
        "source_endpoint": used_endpoint,
    }

    result = {
        "serial_number": serial_number,
        "fabric_name":   fabric_name,
        "ports":         ports,
        "summary":       summary,
    }

    log.info(
        "   RESULT  : %d ports  configured=%d  unconfigured=%d  oper_up=%d  source=%s",
        summary["total"], summary["configured"], summary["unconfigured"],
        summary["oper_up"], used_endpoint,
    )
    log_result("get_switch_ports", result)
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
    # mcp.run(transport="http", host="0.0.0.0", port=9002)