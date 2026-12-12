"""Command-line interface:  python -m sandbox_app <command> [options]

Commands: seed, dashboard, finance, call, settle, notify.
Exit code 0 = the command ran (even if the business outcome was "blocked" or "failed"),
non-zero = bad input (e.g. unknown customer).
"""

import argparse
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from sandbox_app import db, dialer, notifications
from sandbox_app.config import load_config
from sandbox_app.dashboard import get_collection_summary
from sandbox_app.finance_report import get_reconciliation
from sandbox_app.paths import DEFAULT_DB_PATH, RUNTIME_LOG_DIR
from sandbox_app.pricing import compute_settlement_amount
from sandbox_app.seed import seed_database


def _parse_at(text: str | None, local_tz: ZoneInfo) -> datetime:
    """Parse --at. A time without an offset is taken as local time. No --at means 'now'."""
    if text is None:
        return datetime.now(local_tz)  # the only place the real clock is read
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=local_tz)


def _rupees(amount: int | Decimal) -> str:
    return f"Rs {amount:,}"


def cmd_seed(args: argparse.Namespace) -> int:
    counts = seed_database(args.db)
    print(f"Seeded {args.db}")
    for table, count in counts.items():
        print(f"  {table:<14} {count}")
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    summary = get_collection_summary(args.date_from, args.date_to, args.db)
    print(f"Collection dashboard {summary.date_from} to {summary.date_to}")
    print(f"  Total collected : {_rupees(summary.total_collected)}")
    print(f"  Transactions    : {summary.transaction_count}")
    print(f"  Paying loans    : {summary.paying_loans}")
    return 0


def cmd_finance(args: argparse.Namespace) -> int:
    report = get_reconciliation(args.date_from, args.date_to, args.db)
    print(f"Finance reconciliation {report.date_from} to {report.date_to}")
    print(f"  Net collected (SUCCESS) : {_rupees(report.net_collected)}")
    for status, total in report.by_status.items():
        print(f"  {status:<10} count={total.count:<4} amount={_rupees(total.amount)}")
    return 0


def cmd_call(args: argparse.Namespace) -> int:
    config = load_config()
    local_tz = ZoneInfo(config["dialer"]["timezone"])
    now = _parse_at(args.at, local_tz)
    try:
        decision, attempt_id = dialer.place_call(
            args.customer, now, agent_id=args.agent, db_path=args.db, config=config,
            log_path=args.log_dir / "dialer.log",
        )
    except LookupError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    verdict = "ALLOWED" if decision.allowed else "BLOCKED"
    print(f"Call to customer {args.customer} at {now.astimezone(local_tz):%Y-%m-%d %H:%M %Z}: {verdict}")
    print(f"  reason={decision.reason_code} policy={decision.policy} attempt_id={attempt_id}")
    print(f"  logged to {args.log_dir / 'dialer.log'}")
    return 0


def cmd_settle(args: argparse.Namespace) -> int:
    try:
        amount = compute_settlement_amount(args.principal, args.outstanding, args.discount, args.campaign)
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    print(f"Settlement amount: {_rupees(amount)}")
    print(f"  principal={args.principal} outstanding={args.outstanding} "
          f"discount_pct={args.discount} campaign={args.campaign or '-'}")
    return 0


def cmd_notify(args: argparse.Namespace) -> int:
    config = load_config()
    now = _parse_at(args.at, ZoneInfo(config["dialer"]["timezone"]))
    connection = db.connect(args.db)
    try:
        customer = db.get_customer(connection, args.customer)
        loan = db.get_active_loan(connection, args.customer)
    finally:
        connection.close()
    if customer is None:
        print(f"Error: customer {args.customer} not found", file=sys.stderr)
        return 2
    amount_due = args.amount if args.amount is not None else (loan["outstanding"] if loan else 0)

    result = notifications.send_payment_reminder(
        customer, amount_due, now, template_name=args.template, config=config,
        log_path=args.log_dir / "notifications.log",
    )
    if result.success:
        print(f"WhatsApp reminder SENT to customer {args.customer} (template={result.template}, "
              f"message_id={result.message_id})")
    else:
        print(f"WhatsApp reminder FAILED for customer {args.customer} (template={result.template}, "
              f"error={result.error_code}, template_status={result.template_status})")
    print(f"  logged to {args.log_dir / 'notifications.log'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m sandbox_app", description="Collections & Dialer CLI")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite database path")
    parser.add_argument("--log-dir", type=Path, default=RUNTIME_LOG_DIR, help="where call/notify write logs")
    commands = parser.add_subparsers(dest="command", required=True)

    seed = commands.add_parser("seed", help="(re)build the database with deterministic data")
    seed.set_defaults(handler=cmd_seed)

    for name, handler, help_text in (
        ("dashboard", cmd_dashboard, "collection dashboard summary"),
        ("finance", cmd_finance, "finance reconciliation report"),
    ):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--from", dest="date_from", type=date.fromisoformat, default=date(2026, 11, 1))
        sub.add_argument("--to", dest="date_to", type=date.fromisoformat, default=date(2026, 11, 30))
        sub.set_defaults(handler=handler)

    call = commands.add_parser("call", help="simulate placing a call")
    call.add_argument("--customer", type=int, required=True)
    call.add_argument("--at", help="ISO time, e.g. 2026-12-10T19:30 (local time if no offset)")
    call.add_argument("--agent", type=int, default=1)
    call.set_defaults(handler=cmd_call)

    settle = commands.add_parser("settle", help="compute a settlement amount")
    settle.add_argument("--principal", type=Decimal, required=True)
    settle.add_argument("--outstanding", type=Decimal, required=True)
    settle.add_argument("--discount", type=Decimal, default=Decimal("0"))
    settle.add_argument("--campaign")
    settle.set_defaults(handler=cmd_settle)

    notify = commands.add_parser("notify", help="send a WhatsApp payment reminder (simulated)")
    notify.add_argument("--customer", type=int, required=True)
    notify.add_argument("--template")
    notify.add_argument("--amount", type=int)
    notify.add_argument("--at", help="ISO time (local time if no offset)")
    notify.set_defaults(handler=cmd_notify)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
