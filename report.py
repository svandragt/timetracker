import json
from collections import defaultdict
from pathlib import Path

ARCHIVE = Path.home() / ".local/share/timetracker/archive.jsonl"


def fmt(seconds):
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h}:{m:02d}:{s:02d}"


if not ARCHIVE.exists():
    print("No archive found.")
    raise SystemExit

# Aggregate: date -> activity -> seconds
by_date = defaultdict(lambda: defaultdict(int))
for line in ARCHIVE.read_text().splitlines():
    if not line.strip():
        continue
    entry = json.loads(line)
    for a in entry["activities"]:
        by_date[entry["date"]][a["name"]] += a["seconds"]

all_activities = sorted({a for d in by_date.values() for a in d})

for day in sorted(by_date):
    totals = by_date[day]
    day_total = sum(totals.values())
    print(f"\n{day}")
    print("-" * 30)
    for name in all_activities:
        secs = totals.get(name, 0)
        if secs:
            print(f"  {name:<20} {fmt(secs)}")
    print(f"  {'Total':<20} {fmt(day_total)}")
