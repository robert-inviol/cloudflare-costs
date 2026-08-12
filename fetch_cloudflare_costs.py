#!/usr/bin/env python3
"""
Fetch billing data from the Cloudflare API.

Uses:
  - GET /accounts/{id}/subscriptions - Active subscriptions with prices
  - GET /user/billing/history - Historical billing entries

Limitations:
  - Cloudflare does not expose per-resource daily cost breakdowns
  - Daily costs are synthesized from monthly subscription amounts
  - Usage-based charges appear in billing history

Environment variables:
  CLOUDFLARE_ACCOUNT_ID   - Cloudflare account ID
  CLOUDFLARE_API_TOKEN    - API token with Billing:Read permission
  CLOUDFLARE_SYNTH_DAYS   - Optional, days of daily costs to synthesize (default 45)
"""

import os
from datetime import datetime, timedelta
from calendar import monthrange

import requests

ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN")
BASE_URL = "https://api.cloudflare.com/client/v4"

# Synthesis projects TODAY's subscriptions backwards, so a longer window invents
# history for periods when the plan may have differed. Recorded days are preserved
# across runs, so the default only needs to cover the gap since the last run; raise
# it deliberately for a one-off backfill.
SYNTH_DAYS = int(os.environ.get("CLOUDFLARE_SYNTH_DAYS", "45"))


def _headers():
    return {
        "Authorization": f"Bearer {API_TOKEN}",
        "Content-Type": "application/json",
    }


def fetch_subscriptions():
    """Fetch all active account subscriptions."""
    resp = requests.get(
        f"{BASE_URL}/accounts/{ACCOUNT_ID}/subscriptions",
        headers=_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("success"):
        raise RuntimeError(f"Cloudflare API error: {data.get('errors')}")
    return data.get("result", [])


def fetch_billing_history(pages=3):
    """Fetch billing history (paginated)."""
    all_items = []
    for page in range(1, pages + 1):
        resp = requests.get(
            f"{BASE_URL}/user/billing/history",
            headers=_headers(),
            params={"page": page, "per_page": 50, "order": "occured_at", "direction": "desc"},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            break
        items = data.get("result", [])
        if not items:
            break
        all_items.extend(items)
        total_pages = data.get("result_info", {}).get("total_pages", 1)
        if page >= total_pages:
            break
    return all_items


def synthesize_daily_costs(subscriptions):
    """
    Convert subscription data into per-resource daily costs.

    Since Cloudflare doesn't provide per-resource daily breakdowns, we synthesize them
    by dividing monthly subscription prices by days in each month.

    Note: Billing history is not used because it contains only lump-sum invoice amounts
    with no description or line-item breakdown. Those invoices include subscription charges,
    so adding them would double-count. Usage-based charges (e.g. Workers AI neurons,
    Stream minutes) that exceed the subscription base price are not captured here.

    Returns list of dicts matching the format expected by generate_cost_structure.
    """
    today = datetime.now()
    rows = []

    # Process active subscriptions - synthesize the trailing SYNTH_DAYS of daily costs
    # Only use the subscription-level price (component_values contain quantities, not prices)
    for sub in subscriptions:
        name = _subscription_name(sub)
        price = sub.get("price", 0)
        currency = sub.get("currency", "USD")
        product_name = sub.get("product", {}).get("public_name", name)
        service_name = _categorize_description(product_name)

        if price > 0:
            daily_rows = _synthesize_subscription_daily(name, service_name, price, currency, today)
            rows.extend(daily_rows)

    return rows


def _synthesize_subscription_daily(resource_name, service_name, monthly_price, currency, today, days=None):
    """Create synthetic daily cost entries for a subscription over the trailing window."""
    days = SYNTH_DAYS if days is None else days
    rows = []
    for days_ago in range(days):
        date = today - timedelta(days=days_ago)
        days_in_month = monthrange(date.year, date.month)[1]
        daily_cost = monthly_price / days_in_month

        rows.append({
            "date": date.strftime("%Y-%m-%d"),
            "resource_name": resource_name,
            "service_name": service_name,
            "cost": round(daily_cost, 4),
            "currency": currency,
            "source": "subscription",
        })
    return rows


def _subscription_name(sub):
    """Extract a meaningful name from a subscription object."""
    name = sub.get("app", {}).get("install_id") or sub.get("id", "unknown")
    rate_plan = sub.get("rate_plan", {})
    if rate_plan:
        plan_name = rate_plan.get("public_name") or rate_plan.get("id", "")
        if plan_name:
            return sanitize_description(plan_name)
    return sanitize_description(str(name))


def sanitize_description(desc):
    """Sanitize a description for use as a resource name."""
    return desc.replace("/", "_").replace("\\", "_").replace(":", "_").replace(" ", "_").lower()


def _categorize_description(description):
    """Attempt to categorize a billing description."""
    desc_lower = description.lower()
    if any(w in desc_lower for w in ("worker", "pages")):
        return "Workers"
    if any(w in desc_lower for w in ("r2",)):
        return "R2"
    if any(w in desc_lower for w in ("pro", "business", "enterprise")):
        return "CDN"
    if any(w in desc_lower for w in ("argo",)):
        return "Argo Smart Routing"
    if any(w in desc_lower for w in ("load balanc",)):
        return "Load Balancing"
    if any(w in desc_lower for w in ("waf", "bot", "firewall")):
        return "WAF"
    if any(w in desc_lower for w in ("zero trust", "access", "gateway")):
        return "Zero Trust"
    if any(w in desc_lower for w in ("stream",)):
        return "Stream"
    if any(w in desc_lower for w in ("image",)):
        return "Images"
    return "Other"


def validate_config():
    """Validate required environment variables."""
    missing = []
    for var in ["CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN"]:
        if not os.environ.get(var):
            missing.append(var)
    if missing:
        raise ValueError(f"Missing required environment variables: {', '.join(missing)}")


if __name__ == "__main__":
    validate_config()
    print("Fetching subscriptions...")
    subs = fetch_subscriptions()
    print(f"  Found {len(subs)} subscriptions")

    print("Synthesizing daily costs...")
    rows = synthesize_daily_costs(subs)
    print(f"  Generated {len(rows)} daily cost entries")
