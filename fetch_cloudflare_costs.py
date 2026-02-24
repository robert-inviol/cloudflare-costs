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
  CLOUDFLARE_ACCOUNT_ID - Cloudflare account ID
  CLOUDFLARE_API_TOKEN  - API token with Billing:Read permission
"""

import os
from datetime import datetime, timedelta
from calendar import monthrange

import requests

ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN")
BASE_URL = "https://api.cloudflare.com/client/v4"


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


def synthesize_daily_costs(subscriptions, billing_history):
    """
    Convert subscription and billing data into per-resource daily costs.

    Since Cloudflare doesn't provide per-resource daily breakdowns, we synthesize them
    from subscription prices (divided by days in month).

    Billing history is used only for usage-based charges that exceed subscription prices.
    We don't add billing history charges directly because they include subscription costs,
    which would double-count against the synthesized subscription daily costs.

    Returns list of dicts matching the format expected by generate_cost_structure.
    """
    today = datetime.now()
    rows = []

    # Track total monthly subscription price for reconciliation
    total_subscription_price = 0

    # Process active subscriptions - synthesize last 45 days of daily costs
    # Only use the subscription-level price (component_values contain quantities, not prices)
    for sub in subscriptions:
        name = _subscription_name(sub)
        price = sub.get("price", 0)
        currency = sub.get("currency", "USD")
        product_name = sub.get("product", {}).get("public_name", name)
        service_name = _categorize_description(product_name)

        if price > 0:
            total_subscription_price += price
            daily_rows = _synthesize_subscription_daily(name, service_name, price, currency, today)
            rows.extend(daily_rows)

    # Process billing history for usage charges that exceed subscription totals.
    # Each billing history entry is a lump-sum charge that includes subscriptions,
    # so we only capture the overage as "usage_charges".
    seen_periods = set()
    for item in billing_history:
        description = item.get("description", "Unknown charge")
        amount = item.get("amount", 0)
        currency = item.get("currency", "USD")
        occurred_at = item.get("occurred_at")
        item_type = item.get("type", "")

        # Skip credits, refunds, etc.
        if amount <= 0 or item_type in ("credit", "refund"):
            continue

        if occurred_at:
            try:
                date_str = datetime.fromisoformat(occurred_at.replace("Z", "+00:00")).strftime("%Y-%m-%d")
            except (ValueError, AttributeError):
                continue

            period_key = f"{description}_{date_str}"
            if period_key in seen_periods:
                continue
            seen_periods.add(period_key)

            # Only record the usage overage beyond subscription prices
            overage = amount - total_subscription_price
            if overage > 0.005:
                rows.append({
                    "date": date_str,
                    "resource_name": "usage_charges",
                    "service_name": _categorize_description(description),
                    "cost": round(overage, 2),
                    "currency": currency,
                    "source": "billing_history",
                })

    return rows


def _synthesize_subscription_daily(resource_name, service_name, monthly_price, currency, today):
    """Create synthetic daily cost entries for a subscription over the last 45 days."""
    rows = []
    for days_ago in range(45):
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

    print("Fetching billing history...")
    history = fetch_billing_history()
    print(f"  Found {len(history)} billing entries")

    print("Synthesizing daily costs...")
    rows = synthesize_daily_costs(subs, history)
    print(f"  Generated {len(rows)} daily cost entries")
