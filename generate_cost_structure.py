#!/usr/bin/env python3
"""
Generate Cloudflare cost directory structure.

Structure:
  costs/cloudflare/
  ├── by-resource/{resource_name}/cost.json
  └── summary.json
"""

import sys
import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fetch_cloudflare_costs import (
    fetch_subscriptions,
    fetch_billing_history,
    synthesize_daily_costs,
    validate_config,
)

COSTS_DIR = Path("costs/cloudflare")


def sanitize_name(name):
    """Sanitize name for filesystem use."""
    if not name:
        return "_unknown_"
    return name.replace("/", "_").replace("\\", "_").replace(":", "_").replace(" ", "_")


def generate_structure(rows):
    """Generate the directory structure from synthesized daily cost rows."""
    today = datetime.now().strftime("%Y-%m-%d")

    # Clean and recreate
    if COSTS_DIR.exists():
        shutil.rmtree(COSTS_DIR)

    by_resource = COSTS_DIR / "by-resource"
    by_resource.mkdir(parents=True)

    # Determine currency from data
    currencies = set(r.get("currency", "USD") for r in rows)
    currency = currencies.pop() if len(currencies) == 1 else "USD"

    # Get date range
    all_dates = sorted(set(r["date"] for r in rows if r.get("date")))
    data_start = all_dates[0] if all_dates else today
    data_end = all_dates[-1] if all_dates else today

    # Rolling 30-day cutoff from end of data
    data_end_dt = datetime.strptime(data_end, "%Y-%m-%d")
    cutoff_date = (data_end_dt - timedelta(days=30)).strftime("%Y-%m-%d")

    # Aggregate by resource
    resources = {}
    for row in rows:
        resource_name = row.get("resource_name", "_unknown_")
        safe_name = sanitize_name(resource_name)
        date = row.get("date")
        cost = row.get("cost", 0)

        if safe_name not in resources:
            resources[safe_name] = {
                "resource_name": resource_name,
                "categories": set(),
                "daily_costs": {},
                "total_cost": 0,
                "rolling_30d_cost": 0,
                "source": row.get("source", "unknown"),
            }

        if row.get("service_name"):
            resources[safe_name]["categories"].add(row["service_name"])

        if date:
            if date not in resources[safe_name]["daily_costs"]:
                resources[safe_name]["daily_costs"][date] = 0
            resources[safe_name]["daily_costs"][date] += cost

        resources[safe_name]["total_cost"] += cost
        if date and date >= cutoff_date:
            resources[safe_name]["rolling_30d_cost"] += cost

    # Write per-resource files
    for safe_name, data in resources.items():
        resource_dir = by_resource / safe_name
        resource_dir.mkdir(parents=True, exist_ok=True)

        daily_sorted = sorted(data["daily_costs"].items(), key=lambda x: x[0], reverse=True)

        cost_data = {
            "provider": "cloudflare",
            "resource_name": data["resource_name"],
            "resource_group": "account-level",
            "rolling_30d_cost": round(data["rolling_30d_cost"], 2),
            "total_cost": round(data["total_cost"], 2),
            "categories": sorted(data["categories"]),
            "currency": currency,
            "last_updated": today,
            "data_range": {"start": data_start, "end": data_end},
            "daily_costs": {date: round(cost, 4) for date, cost in daily_sorted},
            "provider_metadata": {
                "billing_type": data["source"],
            },
        }

        with open(resource_dir / "cost.json", "w") as f:
            json.dump(cost_data, f, indent=2)

    # Generate summary
    rolling_total = sum(r["rolling_30d_cost"] for r in resources.values())
    total_all_time = sum(r["total_cost"] for r in resources.values())

    top_resources = sorted(resources.items(), key=lambda x: x[1]["rolling_30d_cost"], reverse=True)[:20]

    daily_totals = {}
    for data in resources.values():
        for date, cost in data["daily_costs"].items():
            if date not in daily_totals:
                daily_totals[date] = 0
            daily_totals[date] += cost

    daily_totals_sorted = {k: round(v, 2) for k, v in sorted(daily_totals.items(), reverse=True)}

    by_category_totals = {}
    for safe_name, data in resources.items():
        for cat in data["categories"]:
            if cat not in by_category_totals:
                by_category_totals[cat] = 0
            by_category_totals[cat] += data["rolling_30d_cost"] / len(data["categories"]) if data["categories"] else 0

    by_category_totals = {k: round(v, 2) for k, v in sorted(by_category_totals.items(), key=lambda x: -x[1])}

    categories_seen = set()
    for data in resources.values():
        categories_seen.update(data["categories"])

    summary = {
        "provider": "cloudflare",
        "source": "cloudflare-api",
        "currency": currency,
        "date": today,
        "rolling_30d_cost": round(rolling_total, 2),
        "total_all_time_cost": round(total_all_time, 2),
        "data_range": {"start": data_start, "end": data_end},
        "rolling_30d_cutoff": cutoff_date,
        "resource_count": len(resources),
        "category_count": len(categories_seen),
        "top_20_resources": [
            {"name": name, "rolling_30d_cost": round(data["rolling_30d_cost"], 2)}
            for name, data in top_resources
        ],
        "daily_totals": daily_totals_sorted,
        "by_category": by_category_totals,
    }

    with open(COSTS_DIR / "summary.json", "w") as f:
        json.dump(summary, f, indent=2)

    return summary


def main():
    print("=" * 60)
    print("Cloudflare Cost Structure Generator")
    print("Subscription + billing history data")
    print("=" * 60)
    print()

    validate_config()

    print("[1] Fetching subscriptions...")
    subscriptions = fetch_subscriptions()
    print(f"    Found {len(subscriptions)} subscriptions")

    print("[2] Fetching billing history...")
    billing_history = fetch_billing_history()
    print(f"    Found {len(billing_history)} billing entries")

    print("[3] Synthesizing daily costs...")
    rows = synthesize_daily_costs(subscriptions, billing_history)
    print(f"    Generated {len(rows)} daily cost entries")

    if not rows:
        print("    No data to process")
        return 1

    print("[4] Generating directory structure...")
    summary = generate_structure(rows)

    print()
    print("=" * 60)
    print(f"Generated structure in {COSTS_DIR}/")
    print(f"  Rolling 30-day cost: ${summary['rolling_30d_cost']:,.2f} {summary['currency']}")
    print(f"  Total all-time cost: ${summary['total_all_time_cost']:,.2f} {summary['currency']}")
    print(f"  Data range: {summary['data_range']['start']} to {summary['data_range']['end']}")
    print(f"  Resources: {summary['resource_count']}")
    print(f"  Categories: {summary['category_count']}")
    print()
    print("Top 5 by rolling 30-day cost:")
    for r in summary["top_20_resources"][:5]:
        print(f"  {r['name']}: ${r['rolling_30d_cost']:,.2f}")
    print("=" * 60)

    return 0


if __name__ == "__main__":
    sys.exit(main())
