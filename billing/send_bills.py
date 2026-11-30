"""Text the monthly electric amounts via Twilio: a preview to the owners, then each tenant.

Usage:
    python -m billing.send_bills                          # dry run, everything, for the cycle that last closed
    python -m billing.send_bills --ym 2026-01             # dry run for a specific billing month
    python -m billing.send_bills --mode preview           # only the owners' preview (with every tenant's amount)
    python -m billing.send_bills --mode tenants           # only the tenant texts
    python -m billing.send_bills --send --mode tenants    # actually send
    python -m billing.send_bills --send --only Owner      # send just one recipient (a test; see below)
    python -m billing.send_bills --send --mode tenants --force   # send again even though it already went out

Each successful send is recorded in data/sent_log.json (month + recipient label + time), and a recipient is
skipped if already sent for that billing month. Only successes are recorded, so a re-run retries failures.
A send limited with --only is a TEST: it is recorded with "test": true and never counts as the real text, so a
test before the 1st cannot make the scheduled owner preview or tenant texts skip anyone.
After a real (not --only) run that texts tenants, the owners get a short confirmation listing who
was texted and anyone it failed for. A re-run where everyone was already texted sends no confirmation.
Set SHOW_MESSAGES=1 to print message text; by default logs show only lengths, since the repo's logs are public.

Environment (only needed with --send):
    TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER
    TENANT_PHONES   JSON mapping a recipient to a number or a list of numbers, e.g.
                    {"West Site": "+15551234567", "Owner": ["+15550001111", "+15550002222"]}
                    Tenant keys must match the site names in billing/sites.toml. "Owner" gets the
                    utility-bill summary and the preview of every tenant's amount.
    DASHBOARD_URL   optional; when set, the owner text ends with a link to the dashboard
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys

import requests

from billing import rent as R
from billing.compute import owner_share_for_ym, tenant_charges_for_ym, vacant_site_usage
from billing.config import load_config
from billing.period import billing_period_for_ym, last_closed_billing_ym
from billing.utility import has_bill_tables, reconcile

DB_PATH = "data/energy.sqlite"

MESSAGE = "Hi, power charges for the month are ${amount:,.2f}."


def phones_for(phones: dict, key: str) -> list[str]:
    """Numbers for a recipient; the secret may hold one number or a list of them."""
    value = phones.get(key)
    if value is None:
        return []
    return [value] if isinstance(value, str) else [str(v) for v in value]


def build_messages(ym: str, rent_cfg: dict | None = None) -> list[dict]:
    start, end = billing_period_for_ym(ym)
    conn = sqlite3.connect(DB_PATH)
    try:
        last_day = conn.execute("select max(day) from usage_daily").fetchone()[0]
        results = tenant_charges_for_ym(conn, ym)
        for site, kwh in vacant_site_usage(conn, ym).items():
            print(f"::warning::{site} is vacant but its meter used power above the alert level (counted in the owners' share)")
    finally:
        conn.close()

    if last_day is None or dt.date.fromisoformat(last_day) < end:
        raise RuntimeError(
            f"Data ends {last_day}, but billing period {ym} ends {end}. "
            "Refusing to send bills from incomplete data."
        )

    if rent_cfg is None:  # power-only texts (no RENT_CONFIG): the original one-line message
        return [
            {
                "tenant": row["Tenant"], "amount": float(row["Charge ($)"]), "kwh": float(row["kWh (calc)"]),
                "has_power": True, "rent": 0.0, "internet": 0.0, "storage": 0.0, "total": float(row["Charge ($)"]),
                "body": MESSAGE.format(amount=float(row["Charge ($)"])),
            }
            for _, row in results.iterrows()
        ]

    # Rent, internet and storage on top of power. The text goes out in the month after the power cycle's label.
    cfg = load_config()
    rent_ym = R.next_month(ym)
    unknown = set(rent_cfg["sites"]) - {s.name for s in cfg.sites}
    if unknown:
        raise RuntimeError(f"RENT_CONFIG names sites that do not exist in sites.toml: {sorted(unknown)}")
    power = {row["Tenant"]: row for _, row in results.iterrows()}
    msgs = []
    for site in cfg.sites:
        site_cfg = rent_cfg["sites"].get(site.name)
        if site_cfg is not None and site_cfg.get("idle"):
            continue  # e.g. the worktrader's Airstream: no rent, no text
        row, people = power.get(site.name), cfg.people(site, rent_ym)
        if row is None and people == 0:
            continue  # vacant and nothing owed
        if site_cfg is None:
            raise RuntimeError(f"RENT_CONFIG has no settings for {site.name}; add it, or mark it idle")
        charges = R.charges_for(site_cfg, people, rent_ym)
        amount = float(row["Charge ($)"]) if row is not None else None
        body, total = R.compose_text(rent_cfg, charges, amount)
        msgs.append({
            "tenant": site.name, "amount": amount or 0.0, "kwh": float(row["kWh (calc)"]) if row is not None else 0.0,
            "has_power": row is not None, "total": total, "body": body, **charges,
        })
    return msgs


def _md(d: dt.date) -> str:
    return f"{d.month}/{d.day}"


def build_owner_message(ym: str, tenant_msgs: list[dict], preview: bool = False, dashboard_url: str = "",
                        rent_cfg: dict | None = None) -> str | None:
    """Utility-bill summary for the owners, with every tenant's amount so it can be checked
    before the tenant texts go out. Uses the newest utility bill on file."""
    start, end = billing_period_for_ym(ym)
    conn = sqlite3.connect(DB_PATH)
    try:
        if not has_bill_tables(conn):
            print("::warning::No utility bills in the database; skipping the owner text")
            return None
        rec = reconcile(conn)
        if rec.empty:
            print("::warning::No utility bills with meter detail; skipping the owner text")
            return None
        latest = rec.sort_values("Bill date").iloc[-1]
        owner = owner_share_for_ym(conn, ym)
    finally:
        conn.close()

    farm = float(latest["Farm kWh"])
    seen = (float(latest["Emporia kWh"]) / farm * 100.0) if farm else 0.0
    lines = [
        f"Blachly-Lane bill {_md(dt.date.fromisoformat(latest['Bill date']))}: "
        f"house {float(latest['House kWh']):,.0f} kWh ${float(latest['House $']):,.2f}; "
        f"farm meter {farm:,.0f} kWh ${float(latest['Farm $']):,.2f} (Emporia saw {seen:.1f}% of farm kWh).",
        f"Tenants for {_md(start)} - {_md(end)}:",
    ]
    if rent_cfg:  # full totals, so the owners can check everything before tenants are texted
        lines[-1] = f"Tenant totals (power for {_md(start)} - {_md(end)}):"
        for m in tenant_msgs:
            parts = []
            if m["rent"] > 0:
                parts += [f"rent {R.money(m['rent'])}", f"internet {R.money(m['internet'])}"]
            if m.get("has_power", True):
                parts.append(f"power {R.money(m['amount'])}")
            if m["storage"] > 0:
                parts.append(f"storage {R.money(m['storage'])}")
            lines.append(f"{m['tenant']} {R.money(m['total'])} = " + " + ".join(parts))
        lines.append(f"Total {R.money(sum(m['total'] for m in tenant_msgs))}.")
        idle = sorted(n for n, s in rent_cfg["sites"].items() if s.get("idle"))
        if idle:
            lines.append("Not billed (idle): " + ", ".join(idle) + ".")
    else:
        for m in tenant_msgs:
            lines.append(f"{m['tenant']} ${m['amount']:,.2f} ({m['kwh']:,.0f} kWh)")
        lines.append(f"Total ${sum(m['amount'] for m in tenant_msgs):,.2f}.")
    lines.append(
        f"Not billed to tenants: {owner['total_kwh']:,.0f} kWh (~${owner['total_cost']:,.2f}) = "
        f"your share of shared power {owner['kwh']:,.0f} kWh + vacant sites {owner['vacant_kwh']:,.0f} kWh "
        f"+ grow barn {owner['grow_kwh']:,.0f} kWh."
    )
    if preview:
        lines.append("Tenant texts go out on the 1st.")
    if dashboard_url:
        lines.append(f"Dashboard: {dashboard_url}")
    return "\n".join(lines)


SENT_LOG = "data/sent_log.json"
SHOW_MESSAGES = os.environ.get("SHOW_MESSAGES") == "1"


def build_confirmation(ym: str, sent: list[str], failed: list[str], skipped: list[str]) -> str:
    """Short text to the owners after the tenant texts: who got one, and who did not."""
    start, end = billing_period_for_ym(ym)
    period = f"{start.month}/{start.day} - {end.month}/{end.day}"
    lines = [f"Tenant texts for power {period}:"]
    if sent:
        lines.append("Sent: " + ", ".join(sent) + ".")
    if skipped:
        lines.append("Already sent earlier: " + ", ".join(skipped) + ".")
    if failed:
        lines.append("NOT SENT: " + ", ".join(failed) + ". Check the GitHub Actions log and re-run.")
    return "\n".join(lines)


def say(label: str, body: str) -> None:
    """Log a message. This repo's Actions logs are public, so by default only its length is shown, never the
    amounts. Set SHOW_MESSAGES=1 on your own computer to see the text."""
    if SHOW_MESSAGES:
        print(f"- {label}:\n{body}")
    else:
        enc, n = R.sms_segments(body)
        print(f"- {label}: message ready ({len(body)} characters, {n} text segment{'s' if n != 1 else ''}, {enc}; text hidden in logs)")


def load_sent_log(path: str | None = None) -> list[dict]:
    try:
        with open(path or SENT_LOG, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def was_sent(log: list[dict], ym: str, who: str) -> bool:
    """True if the real text went out; test sends (--only) never count."""
    return any(r.get("ym") == ym and r.get("who") == who and not r.get("test") for r in log)


def record_sent(ym: str, who: str, path: str | None = None, test: bool = False) -> None:
    """Remember a successful send (billing month + recipient label + time; never a number or an amount)."""
    path = path or SENT_LOG
    log = load_sent_log(path)
    entry = {"ym": ym, "who": who, "at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")}
    if test:
        entry["test"] = True
    log.append(entry)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(log, f, indent=1)


def send_sms(to: str, body: str) -> None:
    sid = os.environ["TWILIO_ACCOUNT_SID"]
    token = os.environ["TWILIO_AUTH_TOKEN"]
    r = requests.post(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
        auth=(sid, token),
        data={"To": to, "From": os.environ["TWILIO_FROM_NUMBER"], "Body": body},
        timeout=30,
    )
    if not r.ok:
        # Twilio explains every rejection with a code and message (no secrets in it)
        try:
            err = r.json()
            detail = f"Twilio error {err.get('code')}: {err.get('message')}"
        except ValueError:
            detail = r.text[:300]
        raise RuntimeError(f"HTTP {r.status_code}. {detail}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ym", help="billing month YYYY-MM (default: the cycle that last closed)")
    ap.add_argument("--send", action="store_true", help="actually send (default is dry run)")
    ap.add_argument("--mode", choices=["all", "preview", "tenants"], default="all",
                    help="preview = owners only, tenants = tenant texts only, all = both (default)")
    ap.add_argument("--only", help='only these recipients, comma separated, e.g. "Owner" or "Owner,East Site"')
    ap.add_argument("--force", action="store_true", help="send even to recipients already sent this billing month")
    args = ap.parse_args()

    ym = args.ym or last_closed_billing_ym(dt.date.today())
    rent_cfg = R.load_rent_config()
    if args.send and rent_cfg is None:
        raise RuntimeError(
            "RENT_CONFIG is not set, so the texts would leave out rent. Refusing to send. "
            "Add the RENT_CONFIG secret (see billing/rent.py for its shape)."
        )
    print("Rent settings: " + ("loaded (amounts are private and never printed)" if rent_cfg else "not set, so power-only texts (dry run only)"))
    tenant_msgs = build_messages(ym, rent_cfg)
    dashboard_url = os.environ.get("DASHBOARD_URL", "").strip()
    if dashboard_url and not dashboard_url.startswith("http"):
        raise RuntimeError("DASHBOARD_URL must start with http:// or https://")

    owner_body = None
    if args.mode in ("all", "preview"):
        owner_body = build_owner_message(ym, tenant_msgs, preview=args.mode == "preview", dashboard_url=dashboard_url,
                                         rent_cfg=rent_cfg)
    msgs = tenant_msgs if args.mode in ("all", "tenants") else []

    if args.only:
        wanted = {n.strip() for n in args.only.split(",") if n.strip()}
        unknown = wanted - {m["tenant"] for m in tenant_msgs} - {"Owner"}
        if unknown:
            raise RuntimeError(f"--only names not found among this month's recipients: {sorted(unknown)}")
        msgs = [m for m in msgs if m["tenant"] in wanted]
        if "Owner" not in wanted:
            owner_body = None

    phones = json.loads(os.environ.get("TENANT_PHONES", "{}")) if args.send else {}
    if args.send:
        missing = [m["tenant"] for m in msgs if not phones_for(phones, m["tenant"])]
        if missing:
            raise RuntimeError(f"No phone number for: {missing}")

    print(f"Billing month {ym} ({'SEND' if args.send else 'DRY RUN'}, mode {args.mode})")
    print("Dashboard link: " + ("set, will be added to the owner text" if dashboard_url
                                else "NOT set (add a repository VARIABLE named DASHBOARD_URL under Settings > Secrets and variables > Actions > Variables)"))
    log = load_sent_log() if args.send else []
    testing = bool(args.only)  # a hand-picked send is a test: it never blocks or counts as the real monthly text
    if testing and args.send:
        print("Test send (--only): recorded as a test, so the real scheduled texts will still go out")

    def deliver(who: str, number: str, body: str) -> bool:
        """Send once per billing month per recipient; True on success. Failures are never recorded, so a re-run retries them."""
        if not args.force and not testing and was_sent(log, ym, who):
            print(f"  skipped {who}: already sent for {ym} (use force to send again)")
            skipped.append(who)
            return True
        try:
            send_sms(number, body)
        except Exception as e:  # keep going so one bad number doesn't block the rest
            print(f"  FAILED {who}: {e}")
            return False
        record_sent(ym, who, test=testing)
        if not testing:
            log.append({"ym": ym, "who": who})
        print(f"  sent to {who}" + (" (test)" if testing else ""))
        sent_now.append(who)
        return True

    failed, skipped, sent_now = [], [], []
    if owner_body:
        say("Owner", owner_body)
        if args.send:
            numbers = phones_for(phones, "Owner")
            if not numbers:
                print('  skipped: no "Owner" entry in TENANT_PHONES')
            for i, number in enumerate(numbers, 1):
                if not deliver(f"Owner #{i}", number, owner_body):
                    failed.append(f"Owner #{i}")
    for m in msgs:
        say(m["tenant"], m["body"])
        if args.send:
            for i, number in enumerate(phones_for(phones, m["tenant"]), 1):
                who = m["tenant"] if i == 1 else f"{m['tenant']} #{i}"
                if not deliver(who, number, m["body"]):
                    failed.append(who)

    # Confirmation to the owners once the tenant texts are done (real runs only, and only if this
    # run texted someone or something failed -- not on a re-run where everyone was already texted).
    tenant_failed = [w for w in failed if not w.startswith("Owner")]
    tenant_sent = [w for w in sent_now if not w.startswith("Owner")]
    tenant_skipped = [w for w in skipped if not w.startswith("Owner")]
    if args.send and msgs and not testing and (tenant_sent or tenant_failed):
        body = build_confirmation(ym, tenant_sent, tenant_failed, tenant_skipped)
        say("Owner confirmation", body)
        for i, number in enumerate(phones_for(phones, "Owner"), 1):
            try:
                send_sms(number, body)
                print(f"  confirmation sent to Owner #{i}")
            except Exception as e:
                print(f"  FAILED confirmation to Owner #{i}: {e}")
                failed.append(f"Owner #{i} confirmation")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
