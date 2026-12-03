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


for name in ("update", "batch_update", "append_row", "append_rows", "delete_rows", "clear"):
    setattr(gspread.Worksheet, name, stub(name))

monitor.send_email = lambda subject, body, recipients: print(f"[DRY email to {len(recipients)}] {subject} :: {body}")
monitor.send_zapier = lambda url, message: print(f"[DRY slack{'' if url else ' (no webhook)'}] {message}")

monitor.main()
