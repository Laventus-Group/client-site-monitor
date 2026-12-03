"""Runs monitor.main() against the real Sheet with every write and alert
stubbed out (printed instead), so a change can be tested on live data
without touching the Sheet, Slack or email.

Used by the workflow when dispatched with dry_run=true:
    gh workflow run monitor.yml --ref <branch> -f mode=full -f dry_run=true
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gspread  # noqa: E402
import monitor  # noqa: E402

QUIET = {("History", "append_rows"), ("History", "clear"), ("Incidents", "clear")}


def stub(method):
    def fake(self, *args, **kwargs):
        if (self.title, method) in QUIET:
            print(f"[DRY {self.title}.{method}] ({len(args[0]) if args else 0} rows)")
            return
        print(f"[DRY {self.title}.{method}] {json.dumps(args or kwargs, default=str)[:600]}")
    return fake


for name in ("update", "batch_update", "append_row", "append_rows", "delete_rows", "clear", "add_cols"):
    setattr(gspread.Worksheet, name, stub(name))


class _FakeTab:
    def __getattr__(self, name):
        return lambda *a, **k: print(f"[DRY new tab].{name} {json.dumps(a, default=str)[:200]}")


def fake_add_worksheet(self, title, rows, cols, *args, **kwargs):
    print(f"[DRY add tab] {title}")
    return _FakeTab()


gspread.Spreadsheet.add_worksheet = fake_add_worksheet

monitor.send_email = lambda subject, body, recipients: print(f"[DRY email to {len(recipients)}] {subject} :: {body}")
monitor.send_zapier = lambda url, message: print(f"[DRY slack{'' if url else ' (no webhook)'}] {message}")
monitor.send_to_worker = lambda checks, *args: print(f"[DRY worker ingest] {len(checks)} checks")

if os.environ.get("SMTP_TEST") == "true":
    # Log in to Gmail SMTP and stop -- sends nothing. Tries the STARTTLS
    # port the monitor uses and the SSL port, printing the full error.
    import smtplib
    user, pw = os.environ["ALERT_EMAIL"], monitor.clean_app_password(os.environ["GMAIL_APP_PASSWORD"])
    print(f"app password length: {len(pw)} (Gmail app passwords are 16 letters, spaces optional)")
    for label, connect in (
        ("587 STARTTLS", lambda: smtplib.SMTP("smtp.gmail.com", 587, timeout=20)),
        ("465 SSL", lambda: smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20)),
    ):
        try:
            with connect() as s:
                if label.startswith("587"):
                    s.starttls()
                s.login(user, pw)
                print(f"{label}: LOGIN OK")
        except Exception as e:
            print(f"{label}: {type(e).__name__}: {e}")
    sys.exit(0)

if os.environ.get("EMAIL_TEST") == "true":
    # Sends one real email, through the monitor's own send_email(), to the
    # recipients listed in the Sheet's Settings tab. Nothing else runs.
    import importlib
    importlib.reload(monitor)  # undo the send_email stub above
    sheet = monitor.get_sheets_client().open_by_key(monitor.SPREADSHEET_ID)
    recipients = monitor.load_alert_emails(sheet)
    note = os.environ.get("EMAIL_TEST_NOTE", "")
    monitor.send_email(
        "[Site Monitor] Test email",
        "This is a test from the Client Site Monitor. If you can read this, email alerts work again.\n\n"
        + (note + "\n" if note else ""),
        recipients,
    )
    print(f"Test email sent to {len(recipients)} recipient(s)")
    sys.exit(0)

monitor.main()
