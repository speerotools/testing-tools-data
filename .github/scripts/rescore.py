#!/usr/bin/env python3
"""
rescore.py: the monthly agentic rescore + Airtable write-back.

This is the PRODUCTION scorer. It reimplements `frontend/agentic-scorer-v2.js`
exactly (same weights, same frozen reference bounds, same normalisation), scores
every published vendor from the live base, writes the results back into the
derived-score fields, and regenerates the regression fixtures.

`mcp_research/scorer_v2.py` is the *tuner*: a grid search over weights against
the human overrides. It is not run on a schedule and it never writes to Airtable.
When a tuning run changes the weights, port the new constants into
`frontend/agentic-scorer-v2.js` and into the PARAMS block below, then bump
SCORER_VERSION.

Write contract (see docs/decisions/airtable-derived-scores-2026-08-06.md):

    1. Read inputs, compute new X/Y for every published vendor.
    2. Copy Agentic Map X/Y Computed -> Agentic Map X/Y Previous.
    3. Write new Computed, Scored At (UTC now), Scorer Version, Bounds Version.
    4. Assert every published vendor reads Agentic Score Stale = OK.
    5. Regenerate data/agentic-scorer-fixtures.json.

Writes are all-or-nothing: a pre-write snapshot of every field this script owns
is saved to disk before the first PATCH, and any failure mid-run restores it. A
half-finished rescore would leave the base internally inconsistent across
vendors, which is worse than no rescore at all.

Env:
    AIRTABLE_PAT      : required. Needs data.records:read + data.records:write.
    AIRTABLE_BASE_ID  : required. Default appRX3rtuXifUnvD4.

Usage:
    python sync/rescore.py --dry-run          # report movement, write nothing
    python sync/rescore.py                    # rescore + write-back
    python sync/rescore.py --fixtures-only    # regenerate fixtures, write nothing
    python sync/rescore.py --rederive-bounds --bounds-version 2026-09-01-35v
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

# Ported from Speero-AI/ab-testing-tools-hub sync/rescore.py (scoring unchanged);
# here it lives in .github/scripts/, so the repo root is two levels up.
ROOT = pathlib.Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "data/agentic-scorer-fixtures.json"
ROLLBACK = ROOT / ".rescore-rollback.json"

BASE_ID = os.environ.get("AIRTABLE_BASE_ID", "appRX3rtuXifUnvD4")
DATABASE_TABLE = "tblOx4tapKq2a0sBR"
MASTER_VARIABLES_TABLE = "tbl6FWyYcBfcIq64T"
API_ROOT = "https://api.airtable.com/v0"

# ---------------------------------------------------------------- scorer v2

SCORER_VERSION = "agentic-v2"
BOUNDS_VERSION = "2026-08-06-35v"

# Frozen reference bounds. Re-deriving these moves every vendor at once, so it
# is a deliberate, announced event: never bundled with a routine rescore. Use
# --rederive-bounds with an explicit --bounds-version.
#
# These are the bounds from the 2026-08-06 recalibration on the surviving 35
# published vendors (commit b0417a4), which is what data/agentic-scorer-fixtures.json
# and the baked embed positions actually reflect. frontend/agentic-scorer-v2.js
# was left on the older 37-vendor constants by that commit; it no longer computes
# positions at runtime, so the drift was invisible. Verified by
# sync/test_rescore_parity.py.
REF_X = (-23.104, 100.204)
REF_Y = (-3.600, 48.600)
NORM_LO, NORM_HI = 8.0, 92.0

TIER_W = {"Foundational": 3.0, "Enhanced": 2.0, "Cosmetic": 1.0}

PARAMS = {
    "mcp_type": {"Product": 20.0, "Platform": 0.0, "None": -18.0},
    "mcp_mult": 1.6,
    "api": 4.0,      # Implementation Type contains "Server-Side API"
    "ssdk": 4.0,     # Implementation Type contains "Server-Side"
    "edge": 3.0,     # Implementation Type contains "Edge"
    "dwh": 2.0,      # per Data Warehouse Support link, capped at 3
    "intg": 1.5,     # per Integrations link, capped at 6
    "sdk": 0.4,      # per SDK Languages link, capped at 14
    "ai_mult": 1.8,
}

# Derived-score fields this script owns. Written by field ID so a rename in the
# Airtable UI cannot silently break the pipeline.
F = {
    "x_computed": "fldMR1dUGg6yRJRYe",
    "y_computed": "fldCG6yjX27k881w4",
    "x_previous": "flduQnKgyLYUPWBuC",
    "y_previous": "fldpD0LPIoGRw7QIC",
    "scored_at": "fld8QJZ11V3VIYk20",
    "scorer_version": "fldVcUCSkswY7yYOq",
    "bounds_version": "fldSSpc7gDGwBkOax",
}
# Read-only formula fields used as gates.
F_STALE = "fldmEOzfEJYOODxTv"      # Agentic Score Stale
F_QUADRANT = "fldVJfXXvMMhpKUIV"   # Agentic Quadrant


def tier_sum(link_ids: list[str], tiers: dict[str, str]) -> float:
    return sum(TIER_W.get(tiers.get(i, ""), 0.0) for i in link_ids)


def raw_x(v: dict, tiers: dict[str, str]) -> float:
    p = PARAMS
    s = p["mcp_type"].get(v["mcp_type"] or "None", 0.0)
    s += tier_sum(v["mcp_caps"], tiers) * p["mcp_mult"]
    impl = " ".join(v["impl"])
    # Note: "Server-Side API" satisfies both branches, exactly as the shipped
    # JS does. Kept deliberately identical for parity with the embed.
    if "Server-Side API" in impl:
        s += p["api"]
    if "Server-Side" in impl:
        s += p["ssdk"]
    if "Edge" in impl:
        s += p["edge"]
    s += min(v["n_dwh"], 3) * p["dwh"]
    s += min(v["n_intg"], 6) * p["intg"]
    s += min(v["n_sdk"], 14) * p["sdk"]
    return s


def raw_y(v: dict, tiers: dict[str, str]) -> float:
    return tier_sum(v["ai_caps"], tiers) * PARAMS["ai_mult"]


def normalize(raw: float, ref: tuple[float, float]) -> float:
    lo, hi = ref
    span = (hi - lo) or 1.0
    val = NORM_LO + ((raw - lo) / span) * (NORM_HI - NORM_LO)
    return max(NORM_LO, min(NORM_HI, val))


def derive_bounds(values: list[float], pad: float = 0.08) -> tuple[float, float]:
    mn, mx = min(values), max(values)
    rng = (mx - mn) or 1.0
    return (round(mn - pad * rng, 3), round(mx + pad * rng, 3))


# ---------------------------------------------------------------- airtable io


def _pat() -> str:
    try:
        return os.environ["AIRTABLE_PAT"]
    except KeyError:
        sys.exit("AIRTABLE_PAT is not set")


def _request(method: str, path: str, params: dict | None = None,
             payload: dict | None = None) -> dict:
    url = f"{API_ROOT}/{path}"
    if params:
        url += "?" + "&".join(f"{k}={quote(str(val))}" for k, val in params.items())
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Authorization": f"Bearer {_pat()}"}
    if body:
        headers["Content-Type"] = "application/json"
    for attempt in range(5):
        try:
            req = Request(url, data=body, headers=headers, method=method)
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read() or b"{}")
        except HTTPError as e:
            if e.code == 429 and attempt < 4:
                wait = 2 ** attempt
                print(f"[airtable] 429, sleeping {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            detail = e.read().decode(errors="replace")[:400]
            raise RuntimeError(f"{method} {path} -> {e.code}: {detail}") from e
    raise RuntimeError(f"{method} {path} exhausted retries")


def list_all(table_id: str, **params) -> list[dict]:
    out, offset = [], None
    while True:
        q = {"pageSize": 100, **params}
        if offset:
            q["offset"] = offset
        data = _request("GET", f"{BASE_ID}/{table_id}", q)
        out += data.get("records", [])
        offset = data.get("offset")
        if not offset:
            return out


def patch_records(table_id: str, updates: list[dict]) -> None:
    """PATCH in chunks of 10, typecast off, keyed by field ID."""
    for i in range(0, len(updates), 10):
        chunk = updates[i:i + 10]
        _request("PATCH", f"{BASE_ID}/{table_id}",
                 payload={"records": chunk, "returnFieldsByFieldId": True})
        time.sleep(0.25)  # base is rate-limited to 5 req/sec


# ---------------------------------------------------------------- load


def load() -> tuple[list[dict], dict[str, str]]:
    """Return (published vendor rows, master-variable id -> weight tier)."""
    tiers, names = {}, {}
    for r in list_all(MASTER_VARIABLES_TABLE):
        f = r["fields"]
        names[r["id"]] = f.get("Name") or ""
        if f.get("Weight Tier"):
            tiers[r["id"]] = f["Weight Tier"]

    rows = []
    for r in list_all(DATABASE_TABLE):
        f = r["fields"]
        if not f.get("Publish on Website"):
            continue
        rows.append(dict(
            record_id=r["id"],
            name=f.get("Name", "(unnamed)"),
            mcp_type=f.get("MCP Type") or "None",
            mcp_caps=f.get("MCP Capabilities") or [],
            ai_caps=f.get("AI / Agentic Capabilities") or [],
            impl=[names.get(i, "") for i in (f.get("Implementation Type") or [])],
            n_dwh=len(f.get("Data Warehouse Support") or []),
            n_intg=len(f.get("Integrations") or []),
            n_sdk=len(f.get("SDK Languages") or []),
            override_x=f.get("Agentic Map X Override"),
            override_y=f.get("Agentic Map Y Override"),
            # current stored derived values, needed for the Previous copy
            prior_x=f.get("Agentic Map X Computed"),
            prior_y=f.get("Agentic Map Y Computed"),
            prior_prev_x=f.get("Agentic Map X Previous"),
            prior_prev_y=f.get("Agentic Map Y Previous"),
            prior_scored_at=f.get("Agentic Scored At"),
            prior_scorer_version=f.get("Agentic Scorer Version"),
            prior_bounds_version=f.get("Agentic Bounds Version"),
        ))
    return rows, tiers


# ---------------------------------------------------------------- steps


def score(rows: list[dict], tiers: dict[str, str],
          bounds: tuple[tuple[float, float], tuple[float, float]]) -> None:
    ref_x, ref_y = bounds
    for v in rows:
        v["raw_x"] = raw_x(v, tiers)
        v["raw_y"] = raw_y(v, tiers)
        v["x"] = round(normalize(v["raw_x"], ref_x), 1)
        v["y"] = round(normalize(v["raw_y"], ref_y), 1)
        v["delta_x"] = None if v["prior_x"] is None else round(v["x"] - v["prior_x"], 1)
        v["delta_y"] = None if v["prior_y"] is None else round(v["y"] - v["prior_y"], 1)
        v["data_incomplete"] = not (v["mcp_caps"] or v["ai_caps"])


def _quadrant(x: float, y: float) -> str:
    """Mirror of the Agentic Quadrant formula field, for the dry-run report."""
    if y >= 50:
        return "Agentic-Native" if x >= 50 else "Smart but Manual"
    return "Programmable, Low AI" if x >= 50 else "Pre-AI / Manual"


def report(rows: list[dict], bounds_version: str) -> str:
    fresh = [v for v in rows if v["prior_x"] is None and v["prior_y"] is None]
    moved = [v for v in rows if (v["delta_x"] or 0) or (v["delta_y"] or 0)]
    moved.sort(key=lambda v: -max(abs(v["delta_x"] or 0), abs(v["delta_y"] or 0)))
    overridden = [v for v in rows
                  if v["override_x"] is not None or v["override_y"] is not None]

    lines = [
        f"{len(rows)} published vendors scored "
        f"({SCORER_VERSION}, bounds {bounds_version})",
        f"{len(overridden)} carry a human override",
        f"{sum(1 for v in rows if v['data_incomplete'])} have no capability tags on either axis",
        f"{len(fresh)} have never been scored",
        "",
    ]

    # First run, or newly published vendors: there is no delta to show, so show
    # the values that are about to be written instead of reporting "no movement".
    if fresh:
        lines += [
            f"### First score ({len(fresh)} vendors)",
            "",
            "No prior Computed value, so there is no delta. `drift` is"
            " override minus computed: a large drift means the human and the"
            " formula disagree, and is the signal for override retirement.",
            "",
            "| vendor | X | Y | quadrant | override X/Y | drift X/Y | no tags |",
            "|---|---|---|---|---|---|---|",
        ]
        for v in sorted(fresh, key=lambda v: v["name"].lower()):
            ox, oy = v["override_x"], v["override_y"]
            ov = ", " if ox is None and oy is None else \
                f"{', ' if ox is None else ox}/{', ' if oy is None else oy}"
            dx = ", " if ox is None else f"{round(ox - v['x'], 1):+}"
            dy = ", " if oy is None else f"{round(oy - v['y'], 1):+}"
            drift = ", " if ox is None and oy is None else f"{dx}/{dy}"
            eff_x = v["x"] if ox is None else ox
            eff_y = v["y"] if oy is None else oy
            lines.append(
                f"| {v['name']} | {v['x']} | {v['y']} |"
                f" {_quadrant(eff_x, eff_y)} | {ov} | {drift} |"
                f" {'yes' if v['data_incomplete'] else ''} |"
            )
        lines.append("")

    if not moved:
        if not fresh:
            lines.append("No movement since the previous rescore.")
    else:
        lines += [
            f"### Movement ({len(moved)} vendors)",
            "",
            "| vendor | X | dX | Y | dY | override |",
            "|---|---|---|---|---|---|",
        ]
        for v in moved:
            ov = "yes" if v["override_x"] is not None or v["override_y"] is not None else ""
            lines.append(
                f"| {v['name']} | {v['x']} | {v['delta_x']:+} | "
                f"{v['y']} | {v['delta_y']:+} | {ov} |"
            )
        lines.append("")

    if overridden:
        drifts = []
        for v in overridden:
            d = max(
                abs((v["override_x"] - v["x"]) if v["override_x"] is not None else 0),
                abs((v["override_y"] - v["y"]) if v["override_y"] is not None else 0),
            )
            drifts.append((d, v["name"]))
        drifts.sort(reverse=True)
        agree = [n for d, n in drifts if d <= 5]
        lines += [
            "### Override agreement",
            "",
            f"{len(agree)} of {len(overridden)} overrides sit within 5 points of the"
            " computed value and are candidates for retirement:"
            f" {', '.join(sorted(agree)) or 'none'}.",
            "",
            "Widest disagreement: "
            + ", ".join(f"{n} ({d:.1f})" for d, n in drifts[:5]) + ".",
        ]

    return "\n".join(lines)


def write_back(rows: list[dict], bounds_version: str) -> None:
    """Step 2 + 3, all-or-nothing."""
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    rollback = [
        {"id": v["record_id"], "fields": {
            F["x_computed"]: v["prior_x"],
            F["y_computed"]: v["prior_y"],
            F["x_previous"]: v["prior_prev_x"],
            F["y_previous"]: v["prior_prev_y"],
            F["scored_at"]: v["prior_scored_at"],
            F["scorer_version"]: v["prior_scorer_version"],
            F["bounds_version"]: v["prior_bounds_version"],
        }}
        for v in rows
    ]
    ROLLBACK.write_text(json.dumps(
        {"saved_at": stamp, "records": rollback}, indent=1) + "\n")

    updates = [
        {"id": v["record_id"], "fields": {
            F["x_previous"]: v["prior_x"],
            F["y_previous"]: v["prior_y"],
            F["x_computed"]: v["x"],
            F["y_computed"]: v["y"],
            F["scored_at"]: stamp,
            F["scorer_version"]: SCORER_VERSION,
            F["bounds_version"]: bounds_version,
        }}
        for v in rows
    ]
    try:
        patch_records(DATABASE_TABLE, updates)
    except Exception as e:
        print(f"[rescore] write failed ({e}): restoring pre-write state",
              file=sys.stderr)
        patch_records(DATABASE_TABLE, rollback)
        sys.exit("rescore rolled back; base is unchanged")
    ROLLBACK.unlink(missing_ok=True)
    print(f"[rescore] wrote {len(updates)} records at {stamp}")


def assert_gate() -> None:
    """Step 4: no published vendor may be anything other than OK."""
    bad = []
    for r in list_all(DATABASE_TABLE, returnFieldsByFieldId="true"):
        f = r["fields"]
        if not f.get("fldCZbJmCuVdplDQL"):  # Publish on Website
            continue
        if f.get(F_STALE) != "OK":
            bad.append((f.get("fldNRhgSZsb65ck0T"), f.get(F_STALE)))
    if bad:
        for name, state in bad:
            print(f"  {name}: {state}", file=sys.stderr)
        sys.exit(f"stale gate failed for {len(bad)} published vendors: "
                 "do not publish")
    print("[rescore] stale gate OK for all published vendors")


def write_fixtures(rows: list[dict],
                   bounds: tuple[tuple[float, float], tuple[float, float]],
                   bounds_version: str,
                   tiers_map: dict[str, str] | None = None) -> None:
    """Step 5. Same shape verify_embed_positions.py already consumes."""
    ref_x, ref_y = bounds
    tiers_map = tiers_map or {}
    expected = sorted((
        dict(vendor=v["name"], record_id=v["record_id"], mcp_type=v["mcp_type"],
             computed_x=v["x"], computed_y=v["y"],
             override_x=v["override_x"], override_y=v["override_y"],
             data_incomplete=v["data_incomplete"],
             # The exact inputs these positions were computed from. Without
             # them the parity test has to replay a separately-captured input
             # file, which goes stale the moment a vendor's tags are edited , 
             # and then the test fails on a data change while claiming the
             # formula drifted. Self-contained fixtures test the formula.
             inputs=dict(mcp_type=v["mcp_type"], mcp_caps=list(v["mcp_caps"]),
                         ai_caps=list(v["ai_caps"]), impl=list(v["impl"]),
                         n_dwh=v["n_dwh"], n_intg=v["n_intg"], n_sdk=v["n_sdk"]))
        for v in rows), key=lambda e: e["vendor"].lower())
    # Tier assignments live in Master Variables and can be re-tiered by hand, so
    # they are an input too and belong in the capture.
    used = sorted({c for v in rows for c in list(v["mcp_caps"]) + list(v["ai_caps"])})
    gaps = sorted(e["vendor"] for e in expected if e["data_incomplete"])
    FIXTURES.write_text(json.dumps({
        "generated": datetime.now(timezone.utc).date().isoformat(),
        "source": "sync/rescore.py",
        "note": ("Regression fixtures for the agentic map scorer. Expected "
                 "values are COMPUTED positions before any Agentic Map X/Y "
                 "Override is applied."),
        # Deliberately the JS-side key names, not this module's. The fixtures
        # file is the contract BETWEEN the implementations, so it speaks the
        # vocabulary of frontend/agentic-scorer-v2.js and
        # mcp_research/scorer_v2.py (which read p["cProd"], p["mcpMult"],
        # p["tw"], ...). Emitting PARAMS' own key names here silently broke
        # both of those readers and sync/test_rescore_parity.py.
        "params": {
            "cNone": PARAMS["mcp_type"]["None"],
            "cPlat": PARAMS["mcp_type"]["Platform"],
            "cProd": PARAMS["mcp_type"]["Product"],
            "mcpMult": PARAMS["mcp_mult"],
            "tw": dict(TIER_W),
            "api": PARAMS["api"],
            "ssdk": PARAMS["ssdk"],
            "edge": PARAMS["edge"],
            "dwh": PARAMS["dwh"],
            "intg": PARAMS["intg"],
            "sdk": PARAMS["sdk"],
            "aiMult": PARAMS["ai_mult"],
            "refX": list(ref_x),
            "refY": list(ref_y),
            "scorer_version": SCORER_VERSION,
            "bounds_version": bounds_version,
        },
        "tiers": {c: tiers_map.get(c) for c in used},
        "expected": expected,
        "known_data_gaps": {
            "note": ("Published vendors whose Airtable record carries neither an "
                     "MCP capability nor an AI capability, so their v2 computed "
                     "position leans entirely on infrastructure signals."),
            "vendors": gaps,
        },
    }, indent=2) + "\n")
    print(f"[rescore] wrote {FIXTURES.relative_to(ROOT)} ({len(expected)} vendors)")


# ---------------------------------------------------------------- main


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true",
                    help="score and report movement, write nothing")
    ap.add_argument("--rederive-bounds", action="store_true",
                    help="recompute the frozen reference bounds from the "
                         "current vendor set: moves every vendor at once")
    ap.add_argument("--bounds-version",
                    help="required with --rederive-bounds; label for the new bounds")
    ap.add_argument("--fixtures-only", action="store_true",
                    help="regenerate data/agentic-scorer-fixtures.json and stop; "
                         "writes nothing to Airtable. Use after changing the "
                         "fixtures format, so regenerating the contract file does "
                         "not require faking a rescore event in the base.")
    ap.add_argument("--summary", type=pathlib.Path,
                    help="also write the movement report to this path")
    args = ap.parse_args()

    if args.rederive_bounds and not args.bounds_version:
        sys.exit("--rederive-bounds requires --bounds-version")

    rows, tiers = load()
    if not rows:
        sys.exit("no published vendors found: refusing to write")

    bounds_version = args.bounds_version or BOUNDS_VERSION
    if args.rederive_bounds:
        bounds = (derive_bounds([raw_x(v, tiers) for v in rows]),
                  derive_bounds([raw_y(v, tiers) for v in rows]))
        print(f"[rescore] re-derived bounds: REF_X={bounds[0]} REF_Y={bounds[1]}")
        print("[rescore] port these into frontend/agentic-scorer-v2.js and "
              "the REF_X/REF_Y constants here, then commit")
    else:
        bounds = (REF_X, REF_Y)

    score(rows, tiers, bounds)
    text = report(rows, bounds_version)
    print("\n" + text + "\n")
    if args.summary:
        args.summary.write_text(text + "\n")

    if args.dry_run:
        print("[rescore] dry run: nothing written")
        return

    if args.fixtures_only:
        write_fixtures(rows, bounds, bounds_version, tiers)
        print("[rescore] fixtures only: Airtable untouched")
        return

    write_back(rows, bounds_version)
    assert_gate()
    write_fixtures(rows, bounds, bounds_version, tiers)
    print("[rescore] done. rescore.yml now starts sync.yml, which publishes the new "
          "positions (Agentic Map X/Y Final) to the live map.")


if __name__ == "__main__":
    main()
