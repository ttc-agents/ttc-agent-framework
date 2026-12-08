#!/usr/bin/env python3
"""Aggregate all customer worklogs into one chronological cross-customer index.

Options added 2026-10-26 (token diet): --days N keeps only entries of the last N days,
--no-source prints one source path per customer in a header instead of repeating the
full path on every line (that alone was 16 KB of the old 55 KB file), --no-tags drops
the "By tag" section. Headings are parsed tolerantly: "## 2026-10-23 — title",
"## 2026-10-23 (4) — title", "## 2026-10-23 - title", "## 2026-10-23 (later): title".
"""
import argparse, re, pathlib, datetime, errno, sys, time

# OneDrive Files On-Demand: a worklog can be locked by the sync client or still cloud-only at
# night; the read then fails with EDEADLK / EAGAIN / EBUSY. Retry with backoff, then skip with a WARN.
LOCK_ERRNOS = {errno.EDEADLK, errno.EAGAIN, errno.EBUSY, errno.ETIMEDOUT}
RETRY_DELAYS = (2, 5, 15, 30)


def read_text_retry(path):
    delays = list(RETRY_DELAYS)
    while True:
        try:
            return path.read_text(encoding="utf-8", errors="ignore")
        except OSError as e:
            if e.errno not in LOCK_ERRNOS:
                raise
            if not delays:
                raise
            time.sleep(delays.pop(0))

ENTRY = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2})(.*)$")
SEP = re.compile(r"\s*(?:[—–\-:→]|\(\w+\.?\)\s*[—–\-:→]?)\s*", re.UNICODE)
FIELD = re.compile(r"^-\s+(\w[\w-]*):\s*(.*)$")


def split_title(rest):
    """Title after the date: drop range tails, numbering and the separator."""
    rest = rest.strip()
    # "bis 2026-10-23 - title" / "(4) — title" / "- title" / ": title" / "(later): title"
    m = re.match(r"^(?:(?:bis|to|until)\s+\d{4}-\d{2}-\d{2})?\s*(?:\([^)]*\))?\s*[—–\-:→]?\s*(.*)$", rest)
    return (m.group(1) if m else rest).strip()


def parse_worklog(path):
    # Customer = the folder that OWNS the AI-INFO store (parent of "AI-INFO - DO NOT DELETE"),
    # else the immediate parent (e.g. a Lead's own dir).
    customer = path.parent.parent.name if path.parent.name.startswith("AI-INFO") else path.parent.name
    entries, cur = [], None
    for line in read_text_retry(path).splitlines():
        m = ENTRY.match(line)
        if m:
            cur = {"customer": customer, "date": m.group(1), "title": split_title(m.group(2)),
                   "fields": {}, "source": str(path)}
            entries.append(cur)
        elif cur:
            f = FIELD.match(line)
            if f:
                cur["fields"][f.group(1).lower()] = f.group(2).strip()
    return entries


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--roots", nargs="+", required=True,
                    help="dirs to scan recursively for worklog.md")
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=int, default=0, help="keep only entries of the last N days (0 = all)")
    ap.add_argument("--no-source", action="store_true", help="source path once per customer, not per line")
    ap.add_argument("--no-tags", action="store_true", help="omit the By-tag section")
    args = ap.parse_args()
    entries, skipped = [], []
    for root in args.roots:
        for wl in pathlib.Path(root).rglob("worklog.md"):
            if "worklog-details" in wl.parts or "archive" in wl.parts:
                continue
            try:
                entries.extend(parse_worklog(wl))
            except OSError as e:
                if e.errno not in LOCK_ERRNOS:
                    raise
                skipped.append(str(wl))
                print(f"WARN locked/cloud-only, skipped: {wl}: {e}", file=sys.stderr)
    total = len(entries)
    if args.days:
        cutoff = (datetime.date.today() - datetime.timedelta(days=args.days)).isoformat()
        entries = [e for e in entries if e["date"] >= cutoff]
    entries.sort(key=lambda e: e["date"], reverse=True)
    tags = {}
    for e in entries:
        for t in re.findall(r"#[\w-]+", e["fields"].get("tags", "")):
            tags.setdefault(t, []).append(e)
    lines = [f"# Worklog Index (generated {datetime.date.today()})", ""]
    if args.days:
        lines.append(f"Last {args.days} days: {len(entries)} of {total} entries. Older entries: open the "
                     f"customer worklog directly or use kb_search.")
        lines.append("")
    if args.no_source:
        lines.append("## Sources")
        seen = {}
        for e in entries:
            seen.setdefault(e["customer"], e["source"])
        for c in sorted(seen):
            lines.append(f"- {c}: `{seen[c]}`")
        lines.append("")
    lines.append("## Chronological (newest first)")
    for e in entries:
        cap = e["fields"].get("capability", "")
        src = "" if args.no_source else f" — `{e['source']}`"
        lines.append(f"- **{e['date']}** [{e['customer']}] {e['title']} — {cap}{src}")
    if not args.no_tags:
        lines += ["", "## By tag"]
        for t in sorted(tags):
            items = ", ".join(f"{e['customer']}({e['date']})" for e in tags[t])
            lines.append(f"- {t}: {items}")
    pathlib.Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Indexed {len(entries)} entries (of {total}) from {len(args.roots)} root(s) → {args.out}"
          + (f" (WARN: {len(skipped)} worklog(s) skipped, locked)" if skipped else ""))


if __name__ == "__main__":
    main()
