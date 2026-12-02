"""One-off repair: a gift that was applied twice (double click on the confirm button in the first version of
/admin gift). Keeps the first gift row per member and takes the duplicate days back.

Run on the VPS with the bot STOPPED or at a quiet moment:
    venv/bin/python tools/undo_duplicate_gift.py 45 Scient
Arguments: the gift's days, then the actor's display name as shown in the mod-log line.
"""
import json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from sigma.storage import SUBS_FILE         # noqa: E402
from sigma.services import subs as subsvc   # noqa: E402

days = int(sys.argv[1]); by = sys.argv[2] if len(sys.argv) > 2 else None
subs = json.loads(Path(SUBS_FILE).read_text())
fixed = subsvc.undo_gift(subs, days, by=by)
if not fixed:
    print("nothing to undo - no member has more than one such gift row")
    sys.exit(0)
bak = Path(str(SUBS_FILE) + ".pre-undo")
bak.write_text(Path(SUBS_FILE).read_text())
Path(SUBS_FILE).write_text(json.dumps(subs, indent=2, ensure_ascii=False))
print(f"reversed the duplicate +{days}d gift for {len(fixed)} member(s); previous file kept as {bak.name}")
for uid in fixed:
    print(f"  {uid}  {subs[uid].get('name','')}  -> expires {subs[uid]['expires'][:10]}")
