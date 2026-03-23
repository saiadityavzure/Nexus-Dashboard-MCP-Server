"""
NDFC MCP Server (Read-Only)
Built with fastmcp — covers LAN, SAN, Inventory, Networks & VRFs

Deployment: On-prem @ https://10.212.212.80
Auth:       X-Nd-Apikey + X-Nd-Username (Nexus Dashboard API key)
"""

import os
import logging
import time
import httpx
from fastmcp import FastMCP
from dotenv import load_dotenv

load_dotenv()

# ─── Logging setup ────────────────────────────────────────────────────────────
LOG_FILE  = os.getenv("NDFC_LOG_FILE", "ndfc_mcp.log")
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
log.info("=" * 60)
log.info("NDFC MCP Server starting up")
log.info("Log file : %s", os.path.abspath(LOG_FILE))
log.info("Log level: %s", LOG_LEVEL)

# ─── Configuration ────────────────────────────────────────────────────────────
NDFC_HOST   = os.getenv("NDFC_HOST", "https://10.212.212.80")
API_KEY     = os.getenv("NDFC_API_KEY", "")
ND_USERNAME = os.getenv("NDFC_USERNAME", "admin")
VERIFY_SSL  = os.getenv("NDFC_VERIFY_SSL", "false").lower() == "true"
BASE        = f"{NDFC_HOST}/appcenter/cisco/ndfc/api/v1"

log.info("NDFC host : %s", NDFC_HOST)
log.info("ND user   : %s", ND_USERNAME)
log.info("SSL verify: %s", VERIFY_SSL)
log.info("API key   : %s...%s", API_KEY[:6], API_KEY[-4:] if len(API_KEY) > 10 else "")
log.info("=" * 60)

# ─── HTTP client ──────────────────────────────────────────────────────────────
def get_headers() -> dict:
    return {
        "X-Nd-Apikey":   API_KEY,
        "X-Nd-Username": ND_USERNAME,
        "Content-Type":  "application/json",
    }


def get(path: str, params: dict = None, tool_name: str = "") -> dict | list:
    """Perform a GET request against the NDFC REST API with full logging."""
    url   = f"{BASE}{path}"
    label = tool_name or path
    log.info(">> TOOL    : %s", label)
    log.info("   GET     : %s", url)
    if params:
        log.info("   PARAMS  : %s", params)

    start = time.monotonic()
    try:
        with httpx.Client(verify=VERIFY_SSL, timeout=30) as client:
            resp = client.get(url, headers=get_headers(), params=params)

        elapsed = (time.monotonic() - start) * 1000
        log.info("   STATUS  : %s  (%.0f ms)", resp.status_code, elapsed)

        if resp.status_code == 200:
            data  = resp.json()
            count = len(data) if isinstance(data, list) else 1
            log.info("   RESULT  : OK — %d item(s) returned", count)
            return data

        if resp.status_code == 401:
            log.error("   ERROR   : 401 Unauthorized — check NDFC_API_KEY / NDFC_USERNAME")
            return {"error": "Unauthorized — check NDFC_API_KEY and NDFC_USERNAME in .env"}

        if resp.status_code == 404:
            log.warning("   ERROR   : 404 Not Found — %s", path)
            return {"error": f"Resource not found: {path}"}

        if resp.status_code == 405:
            log.warning("   ERROR   : 405 Method Not Allowed — endpoint unsupported: %s", path)
            return {"error": f"Endpoint not supported on this NDFC version: {path}"}

        if resp.status_code == 500:
            try:
                detail = resp.json()
            except Exception:
                detail = resp.text
            log.error("   ERROR   : 500 Internal Server Error — %s", detail)
            return {"error": "NDFC server error (500)", "detail": detail}

        resp.raise_for_status()
        return resp.json()

    except httpx.ConnectError:
        log.error("   ERROR   : Cannot connect to %s", NDFC_HOST)
        return {"error": f"Cannot connect to {NDFC_HOST}"}
    except httpx.TimeoutException:
        log.error("   ERROR   : Request timed out after 30s — %s", url)
        return {"error": f"Request timed out: {url}"}
    except Exception as exc:
        log.exception("   ERROR   : Unexpected error — %s", exc)
        return {"error": str(exc)}


# ─── MCP Server ───────────────────────────────────────────────────────────────
mcp = FastMCP("ndfc")


# ══════════════════════════════════════════════════════════════════════════════
# FABRIC & VXLAN
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def list_fabrics() -> dict:
    """List all fabrics managed by NDFC, including their type and state."""
    return get("/lan-fabric/rest/control/fabrics", tool_name="list_fabrics")


@mcp.tool()
def get_fabric_detail(fabric_name: str) -> dict:
    """
    Get full configuration detail for a specific fabric.

    Args:
        fabric_name: The name of the fabric (e.g. 'PROD-FABRIC-1')
    """
    return get(f"/lan-fabric/rest/control/fabrics/{fabric_name}", tool_name="get_fabric_detail")


@mcp.tool()
def get_fabric_health(fabric_name: str) -> dict:
    """
    Get the health and operational status of a fabric.
    Returns operStatus, templateName, fabricType and sync state.
    Health info is embedded in the fabric detail response.

    Args:
        fabric_name: The name of the fabric
    """
    data = get(f"/lan-fabric/rest/control/fabrics/{fabric_name}", tool_name="get_fabric_health")
    if isinstance(data, dict) and "error" not in data:
        # Extract just the health-relevant fields for a clean summary
        return {
            "fabricName":    data.get("fabricName"),
            "fabricType":    data.get("fabricType"),
            "operStatus":    data.get("operStatus"),
            "templateName":  data.get("templateName"),
            "replicationMode": data.get("replicationMode"),
            "deviceType":    data.get("deviceType"),
            "provisionMode": data.get("provisionMode"),
        }
    return data


@mcp.tool()
def get_topology(fabric_name: str) -> dict:
    """
    Get the topology (nodes and links) of a fabric.

    Args:
        fabric_name: The name of the fabric
    """
    return get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/topology", tool_name="get_topology")


@mcp.tool()
def list_fabric_policies(fabric_name: str) -> dict:
    """
    List all policies applied to switches in a fabric.

    Args:
        fabric_name: The name of the fabric
    """
    return get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/policies", tool_name="list_fabric_policies")


# ══════════════════════════════════════════════════════════════════════════════
# INVENTORY & SWITCHES
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def list_switches(fabric_name: str) -> dict:
    """
    List all switches discovered in a fabric, with their role and status.

    Args:
        fabric_name: The name of the fabric
    """
    return get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/inventory", tool_name="list_switches")


@mcp.tool()
def get_switch_detail(fabric_name: str, serial_number: str) -> dict:
    """
    Get detailed information about a specific switch.

    Args:
        fabric_name: The name of the fabric
        serial_number: The switch serial number (e.g. 'FDO12345XYZ')
    """
    return get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/inventory/{serial_number}", tool_name="get_switch_detail")


@mcp.tool()
def get_switch_interfaces(serial_number: str) -> dict:
    """
    Get all interfaces and their operational state for a switch.

    Args:
        serial_number: The switch serial number
    """
    return get("/lan-fabric/rest/interface", params={"serialNumber": serial_number}, tool_name="get_switch_interfaces")


@mcp.tool()
def get_config_diff(fabric_name: str) -> dict:
    """
    Show the diff between intended (NDFC) config and running config for all
    switches in a fabric. Useful for spotting out-of-sync devices.

    Args:
        fabric_name: The name of the fabric
    """
    return get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/config-diff", tool_name="get_config_diff")


@mcp.tool()
def get_poap_devices(fabric_name: str) -> dict:
    """
    List devices pending POAP (Power-On Auto Provisioning) in a fabric.

    Args:
        fabric_name: The name of the fabric
    """
    return get(f"/lan-fabric/rest/control/fabrics/{fabric_name}/inventory/poap", tool_name="get_poap_devices")


@mcp.tool()
def get_switch_modules(serial_number: str) -> dict:
    """
    List the linecards and modules installed in a specific switch.

    Args:
        serial_number: The switch serial number
    """
    return get("/lan-fabric/rest/control/inventory/modules", params={"serialNumber": serial_number}, tool_name="get_switch_modules")


# ══════════════════════════════════════════════════════════════════════════════
# NETWORKS & VRFs
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def list_networks(fabric_name: str) -> dict:
    """
    List all overlay networks (VLANs/VNIs) defined in a fabric.

    Args:
        fabric_name: The name of the fabric
    """
    return get("/lan-fabric/rest/control/networks", params={"fabric": fabric_name}, tool_name="list_networks")


@mcp.tool()
def get_network_detail(network_name: str) -> dict:
    """
    Get VLAN, VNI, and gateway details for a specific network.

    Args:
        network_name: The name of the network (e.g. 'PROD-WEB-NET')
    """
    return get(f"/lan-fabric/rest/control/networks/{network_name}", tool_name="get_network_detail")


@mcp.tool()
def get_network_attachments(network_name: str) -> dict:
    """
    Show which switches a network is deployed/attached to.

    Args:
        network_name: The name of the network
    """
    return get("/lan-fabric/rest/control/networks/attachments", params={"networkNames": network_name}, tool_name="get_network_attachments")


@mcp.tool()
def list_vrfs(fabric_name: str) -> dict:
    """
    List all VRFs defined in a fabric.

    Args:
        fabric_name: The name of the fabric
    """
    return get("/lan-fabric/rest/control/vrfs", params={"fabric": fabric_name}, tool_name="list_vrfs")


@mcp.tool()
def get_vrf_detail(vrf_name: str) -> dict:
    """
    Get route targets, L3 VNI, and status for a specific VRF.

    Args:
        vrf_name: The name of the VRF (e.g. 'PROD-VRF')
    """
    return get(f"/lan-fabric/rest/control/vrfs/{vrf_name}", tool_name="get_vrf_detail")


@mcp.tool()
def get_vrf_attachments(vrf_name: str) -> dict:
    """
    Show which switches a VRF is attached/deployed to.

    Args:
        vrf_name: The name of the VRF
    """
    return get("/lan-fabric/rest/control/vrfs/attachments", params={"vrfNames": vrf_name}, tool_name="get_vrf_attachments")


# ══════════════════════════════════════════════════════════════════════════════
# SAN & ZONING
# ══════════════════════════════════════════════════════════════════════════════

# @mcp.tool()
# def list_vsans() -> dict:
#     """List all VSANs across SAN fabrics."""
#     return get("/san-fabric/rest/san/vsans", tool_name="list_vsans")


# @mcp.tool()
# def list_san_switches() -> dict:
#     """List all switches in the SAN fabric with their state."""
#     return get("/san-fabric/rest/san/switches", tool_name="list_san_switches")


# @mcp.tool()
# def list_zones(vsan_id: str) -> dict:
#     """
#     List all zones in a VSAN.

#     Args:
#         vsan_id: The VSAN ID (e.g. '100')
#     """
#     return get("/san-fabric/rest/san/zones", params={"vsanId": vsan_id}, tool_name="list_zones")


# @mcp.tool()
# def get_zone_members(zone_name: str, vsan_id: str) -> dict:
#     """
#     Get the WWNs and aliases that are members of a specific zone.

#     Args:
#         zone_name: The name of the zone
#         vsan_id: The VSAN ID the zone belongs to
#     """
#     return get(f"/san-fabric/rest/san/zones/{zone_name}/members", params={"vsanId": vsan_id}, tool_name="get_zone_members")


# @mcp.tool()
# def lookup_wwn(wwn: str) -> dict:
#     """
#     Look up a device or host by its WWN (World Wide Name).

#     Args:
#         wwn: The WWN to look up (e.g. '20:00:00:25:b5:00:00:01')
#     """
#     return get("/san-fabric/rest/san/switches/nondcnm-attached", params={"wwn": wwn}, tool_name="lookup_wwn")


# ─── Entry point ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    log.info("Starting MCP server — transport=SSE host=0.0.0.0 port=9002")
    mcp.run(transport="sse", host="0.0.0.0", port=9002)