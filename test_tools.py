"""
NDFC MCP Server — Tool Test Suite
Tests all 25 tools against your live NDFC instance.

Usage:
    python3 test_tools.py

Set FABRIC and SWITCH_ID before running to match your environment.
"""

import os
import sys
import json
import time
import httpx
from dotenv import load_dotenv
from datetime import datetime

load_dotenv()

# ─── Configuration ────────────────────────────────────────────────────────────
NDFC_HOST   = os.getenv("NDFC_HOST",     "https://10.212.212.80")
API_KEY     = os.getenv("NDFC_API_KEY",  "")
ND_USERNAME = os.getenv("NDFC_USERNAME", "admin")
VERIFY_SSL  = os.getenv("NDFC_VERIFY_SSL", "false").lower() == "true"

BASE_MANAGE  = f"{NDFC_HOST}/api/v1/manage"
BASE_NDFC    = f"{NDFC_HOST}/appcenter/cisco/ndfc/api/v1"
BASE_ANALYZE = f"{NDFC_HOST}/api/v1/analyze"

# ─── SET THESE TO MATCH YOUR ENVIRONMENT ──────────────────────────────────────
FABRIC      = ""   # e.g. "site1"  — auto-discovered if left empty
SWITCH_ID   = ""   # e.g. "FDO12345XYZ" — auto-discovered if left empty
VRF_NAME    = ""   # e.g. "PROD-VRF" — auto-discovered if left empty
NETWORK_NAME = ""  # e.g. "PROD-NET" — auto-discovered if left empty
# ─────────────────────────────────────────────────────────────────────────────

HEADERS = {
    "X-Nd-Apikey":   API_KEY,
    "X-Nd-Username": ND_USERNAME,
    "Content-Type":  "application/json",
}

# ─── Result tracking ──────────────────────────────────────────────────────────
results = []

def req(method, url, params=None, body=None):
    try:
        with httpx.Client(verify=VERIFY_SSL, timeout=20) as client:
            r = client.request(method, url, headers=HEADERS,
                               params=params, json=body)
        return r.status_code, r.json() if r.content else {}
    except Exception as e:
        return 0, {"error": str(e)}


def test(name, method, url, params=None, body=None,
         expect_type=None, skip_reason=None):
    """Run one test and record the result."""
    if skip_reason:
        results.append({"name": name, "status": "SKIP",
                        "reason": skip_reason, "ms": 0})
        print(f"  SKIP  {name:<40}  {skip_reason}")
        return None

    t0 = time.monotonic()
    code, data = req(method, url, params=params, body=body)
    ms = int((time.monotonic() - t0) * 1000)

    # Determine pass/fail
    if code == 0:
        status = "FAIL"
        reason = data.get("error", "Connection error")
    elif code == 200:
        if expect_type and not isinstance(data, expect_type):
            status = "WARN"
            reason = f"Expected {expect_type.__name__}, got {type(data).__name__}"
        elif isinstance(data, dict) and "error" in data:
            status = "WARN"
            reason = data["error"]
        else:
            status = "PASS"
            reason = f"{len(data)} items" if isinstance(data, list) else "ok"
    elif code in (404, 405):
        status = "FAIL"
        reason = f"HTTP {code} — endpoint wrong for this NDFC version"
    elif code == 401:
        status = "FAIL"
        reason = "HTTP 401 — auth failed"
    elif code >= 500:
        status = "FAIL"
        reason = f"HTTP {code} — server error"
    else:
        status = "WARN"
        reason = f"HTTP {code}"

    icon = {"PASS": "  PASS", "FAIL": "  FAIL", "WARN": "  WARN"}[status]
    print(f"{icon}  {name:<40}  {ms:>4}ms  {reason}")
    results.append({"name": name, "status": status,
                    "reason": reason, "ms": ms, "code": code})
    return data if code == 200 else None


def section(title):
    print(f"\n{'─' * 60}")
    print(f"  {title}")
    print(f"{'─' * 60}")


# ══════════════════════════════════════════════════════════════════════════════
# MAIN TEST RUNNER
# ══════════════════════════════════════════════════════════════════════════════

print(f"\n{'═' * 60}")
print(f"  NDFC MCP Tool Test Suite")
print(f"  Host    : {NDFC_HOST}")
print(f"  User    : {ND_USERNAME}")
print(f"  Started : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
print(f"{'═' * 60}")

# ─── Auto-discover fabric and switch if not set ────────────────────────────────
section("0. Auto-discovery")

fab_data = test("discover fabrics", "GET",
                f"{BASE_MANAGE}/fabricsSummaryBrief", expect_type=list)

if fab_data and isinstance(fab_data, list) and len(fab_data) > 0:
    if not FABRIC:
        # pick first fabric name found
        for f in fab_data:
            name = f.get("fabricName") or f.get("name") or f.get("fabricId")
            if name:
                FABRIC = name
                break
    print(f"         Using fabric  : {FABRIC}")
else:
    print("         No fabrics found — some tests will be skipped")

if FABRIC:
    sw_data = test("discover switches", "GET",
                   f"{BASE_MANAGE}/fabrics/{FABRIC}/switches", expect_type=list)
    if sw_data and isinstance(sw_data, list) and len(sw_data) > 0:
        if not SWITCH_ID:
            sw = sw_data[0]
            SWITCH_ID = (sw.get("serialNumber") or sw.get("switchId")
                         or sw.get("id") or "")
        print(f"         Using switch  : {SWITCH_ID}")

    vrf_data = test("discover VRFs", "GET",
                    f"{BASE_NDFC}/lan-fabric/rest/control/vrfs",
                    params={"fabric": FABRIC}, expect_type=list)
    if vrf_data and isinstance(vrf_data, list) and len(vrf_data) > 0:
        if not VRF_NAME:
            VRF_NAME = vrf_data[0].get("vrfName", "")
        print(f"         Using VRF     : {VRF_NAME}")

    net_data = test("discover networks", "GET",
                    f"{BASE_NDFC}/lan-fabric/rest/control/networks",
                    params={"fabric": FABRIC}, expect_type=list)
    if net_data and isinstance(net_data, list) and len(net_data) > 0:
        if not NETWORK_NAME:
            NETWORK_NAME = net_data[0].get("networkName", "")
        print(f"         Using network : {NETWORK_NAME}")

# ─── CONNECTIVITY ─────────────────────────────────────────────────────────────
section("1. Connectivity")
test("test_connection [fabricsSummaryBrief]", "GET",
     f"{BASE_MANAGE}/fabricsSummaryBrief")
test("test_connection [switches/summary]",    "GET",
     f"{BASE_MANAGE}/inventory/switches/summary")

# ─── FABRIC ───────────────────────────────────────────────────────────────────
section("2. Fabric (Read)")
test("get_fabrics",        "GET", f"{BASE_MANAGE}/fabricsSummaryBrief",
     expect_type=list)
test("get_fabric_detail",  "GET", f"{BASE_MANAGE}/fabrics/{FABRIC}",
     skip_reason="no fabric" if not FABRIC else None)
test("get_fabric_summary", "GET", f"{BASE_MANAGE}/fabrics/{FABRIC}/summary",
     skip_reason="no fabric" if not FABRIC else None)

# ─── SWITCHES ─────────────────────────────────────────────────────────────────
section("3. Switches (Read)")
test("get_switches",      "GET",
     f"{BASE_MANAGE}/fabrics/{FABRIC}/switches",
     expect_type=list,
     skip_reason="no fabric" if not FABRIC else None)
test("get_switch_detail", "GET",
     f"{BASE_MANAGE}/fabrics/{FABRIC}/switches/{SWITCH_ID}",
     skip_reason="no switch" if not SWITCH_ID else None)

# ─── VRFs READ ────────────────────────────────────────────────────────────────
section("4. VRFs (Read)")
test("get_vrfs",           "GET",
     f"{BASE_NDFC}/lan-fabric/rest/control/vrfs",
     params={"fabric": FABRIC}, expect_type=list,
     skip_reason="no fabric" if not FABRIC else None)
test("get_vrf_attachments", "GET",
     f"{BASE_NDFC}/lan-fabric/rest/control/vrfs/attachments",
     params={"vrfNames": VRF_NAME},
     skip_reason="no VRF" if not VRF_NAME else None)

# ─── VRFs WRITE (dry run — no actual create) ──────────────────────────────────
section("5. VRFs (Write) — endpoint reachability only")
# We POST with intentionally bad data to check if endpoint exists (expect 400/422, not 404/405)
test("create_vrf [endpoint check]", "POST",
     f"{BASE_NDFC}/lan-fabric/rest/top-down/v2/fabrics/{FABRIC}/vrfs",
     body={"_test": True},
     skip_reason="no fabric" if not FABRIC else None)
test("attach_vrf [endpoint check]", "POST",
     f"{BASE_NDFC}/lan-fabric/rest/top-down/v2/fabrics/{FABRIC}/vrfs/attachments",
     body={"_test": True},
     skip_reason="no fabric" if not FABRIC else None)
test("deploy_vrf [endpoint check]", "POST",
     f"{BASE_NDFC}/lan-fabric/rest/top-down/fabrics/{FABRIC}/vrfs/deploy",
     body={"vrfNames": []},
     skip_reason="no fabric" if not FABRIC else None)

# ─── NETWORKS READ ────────────────────────────────────────────────────────────
section("6. Networks (Read)")
test("get_networks",            "GET",
     f"{BASE_NDFC}/lan-fabric/rest/control/networks",
     params={"fabric": FABRIC}, expect_type=list,
     skip_reason="no fabric" if not FABRIC else None)
test("get_network_attachments", "GET",
     f"{BASE_NDFC}/lan-fabric/rest/control/networks/attachments",
     params={"networkNames": NETWORK_NAME},
     skip_reason="no network" if not NETWORK_NAME else None)

# ─── NETWORKS WRITE (dry run) ─────────────────────────────────────────────────
section("7. Networks (Write) — endpoint reachability only")
test("create_network [endpoint check]", "POST",
     f"{BASE_NDFC}/lan-fabric/rest/top-down/v2/fabrics/{FABRIC}/networks",
     body={"_test": True},
     skip_reason="no fabric" if not FABRIC else None)
test("attach_network [endpoint check]", "POST",
     f"{BASE_NDFC}/lan-fabric/rest/top-down/v2/fabrics/{FABRIC}/networks/attachments",
     body={"_test": True},
     skip_reason="no fabric" if not FABRIC else None)
test("deploy_network [endpoint check]", "POST",
     f"{BASE_NDFC}/lan-fabric/rest/top-down/fabrics/{FABRIC}/networks/deploy",
     body={"networkNames": []},
     skip_reason="no fabric" if not FABRIC else None)

# ─── INTERFACES ───────────────────────────────────────────────────────────────
section("8. Interfaces")
test("get_interfaces [fabric overview]", "GET",
     f"{BASE_MANAGE}/fabrics/{FABRIC}/interfacesOverview",
     skip_reason="no fabric" if not FABRIC else None)
test("get_interfaces [switch detail]",   "GET",
     f"{BASE_NDFC}/lan-fabric/rest/interface",
     params={"serialNumber": SWITCH_ID},
     skip_reason="no switch" if not SWITCH_ID else None)
test("provision_interface [endpoint check]", "POST",
     f"{BASE_NDFC}/lan-fabric/rest/interface",
     body={"_test": True},
     skip_reason="no switch" if not SWITCH_ID else None)
test("deploy_interface [endpoint check]",    "POST",
     f"{BASE_NDFC}/lan-fabric/rest/interface/deploy",
     body={"_test": True},
     skip_reason="no switch" if not SWITCH_ID else None)

# ─── LIVE DATA ────────────────────────────────────────────────────────────────
section("9. Live Switch Data (NX-API)")
test("exec_nxapi [endpoint check]", "POST",
     f"{BASE_NDFC}/lan-fabric/rest/control/fabrics/nxapi/exec",
     body={"serialNumber": SWITCH_ID, "command": "show version",
           "commandType": "show"},
     skip_reason="no switch" if not SWITCH_ID else None)

# ─── TOPOLOGY & ALARMS ────────────────────────────────────────────────────────
section("10. Topology & Alarms")
test("get_topology [switches]", "GET",
     f"{BASE_MANAGE}/fabrics/{FABRIC}/switches",
     skip_reason="no fabric" if not FABRIC else None)
test("get_topology [links]",    "GET",
     f"{BASE_NDFC}/lan-fabric/rest/control/links",
     params={"fabricName": FABRIC},
     skip_reason="no fabric" if not FABRIC else None)
test("get_alarms",  "GET", f"{BASE_ANALYZE}/anomalies/details",
     params={"fabricName": FABRIC} if FABRIC else None)
test("get_events",  "GET", f"{BASE_MANAGE}/fabricAuditRecords",
     params={"fabricName": FABRIC} if FABRIC else None)

# ─── GENERIC ──────────────────────────────────────────────────────────────────
section("11. Generic")
test("query_ndfc [manage]",  "GET", f"{BASE_MANAGE}/fabricsSummaryBrief")
test("query_ndfc [ndfc]",    "GET",
     f"{BASE_NDFC}/lan-fabric/rest/control/fabrics")
test("query_ndfc [analyze]", "GET", f"{BASE_ANALYZE}/anomalies/summary")

# ══════════════════════════════════════════════════════════════════════════════
# SUMMARY REPORT
# ══════════════════════════════════════════════════════════════════════════════
print(f"\n{'═' * 60}")
print(f"  RESULTS SUMMARY")
print(f"{'═' * 60}")

passed  = [r for r in results if r["status"] == "PASS"]
failed  = [r for r in results if r["status"] == "FAIL"]
warned  = [r for r in results if r["status"] == "WARN"]
skipped = [r for r in results if r["status"] == "SKIP"]

total = len(results)
print(f"  Total  : {total}")
print(f"  PASS   : {len(passed)}")
print(f"  WARN   : {len(warned)}")
print(f"  FAIL   : {len(failed)}")
print(f"  SKIP   : {len(skipped)}")

if warned:
    print(f"\n  Warnings:")
    for r in warned:
        print(f"    {r['name']:<40}  {r['reason']}")

if failed:
    print(f"\n  Failures:")
    for r in failed:
        print(f"    {r['name']:<40}  {r['reason']}")

if skipped:
    print(f"\n  Skipped (missing env/fabric/switch):")
    for r in skipped:
        print(f"    {r['name']:<40}  {r['reason']}")

avg_ms = (sum(r["ms"] for r in results if r["ms"] > 0)
          / max(len([r for r in results if r["ms"] > 0]), 1))
print(f"\n  Avg response time : {avg_ms:.0f} ms")
print(f"  Finished          : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
print(f"{'═' * 60}\n")

# Save JSON report
report_path = "ndfc_test_report.json"
with open(report_path, "w") as f:
    json.dump({
        "host": NDFC_HOST, "fabric": FABRIC, "switch": SWITCH_ID,
        "summary": {"total": total, "pass": len(passed), "warn": len(warned),
                    "fail": len(failed), "skip": len(skipped)},
        "results": results,
    }, f, indent=2)
print(f"  Full report saved to: {report_path}\n")

sys.exit(1 if failed else 0)