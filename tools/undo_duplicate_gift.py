"""One-off repair: a gift that was applied twice (double click on the confirm button in the first version of
/admin gift). Keeps the first gift row per member and takes the duplicate days back.

Run on the VPS (the bot can stay up):
    venv/bin/python tools/undo_duplicate_gift.py 45 Scient            # repair only
    venv/bin/python tools/undo_duplicate_gift.py 45 Scient --dm       # repair + correction DM to each affected member
Arguments: the gift's days, the actor's display name as shown in the mod-log line, optional --dm.
"""
import asyncio, json, sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from sigma.storage import SUBS_FILE          # noqa: E402
from sigma.services import subs as subsvc    # noqa: E402
from sigma.config import BOT_TOKEN           # noqa: E402

API = "https://discord.com/api/v10"
HDR = {"Authorization": f"Bot {BOT_TOKEN}", "User-Agent": "SigmaGiftRepair/1.0", "Content-Type": "application/json"}


def dm_text(days: int, exp: datetime) -> str:
    return (f"Quick correction on the Sigma Pro gift: it is **{days} days**, not {days * 2}. The second message you got "
            f"was a duplicate (our mistake). Your membership now expires on **{exp:%d %b %Y}** - `/mysub` shows the same.")


async def send_dms(fixed: list, subs: dict, days: int):
    import aiohttp
    sent = 0
    async with aiohttp.ClientSession() as s:
        for uid in fixed:
            exp = subsvc.expiry(subs[uid])
            if exp is None:
                continue
            try:
                async with s.post(f"{API}/users/@me/channels", headers=HDR, json={"recipient_id": str(uid)}) as r:
                    if r.status != 200:
                        print(f"  DM channel failed for {uid}: {r.status}"); continue
                    ch = (await r.json())["id"]
                async with s.post(f"{API}/channels/{ch}/messages", headers=HDR, json={"content": dm_text(days, exp)}) as r:
                    if r.status in (200, 201):
                        sent += 1
                    else:
                        print(f"  DM failed for {uid} ({subs[uid].get('name','')}): {r.status} - DMs probably closed")
            except Exception as e:
                print(f"  DM error for {uid}: {e}")
            await asyncio.sleep(1.0)
    print(f"{sent}/{len(fixed)} correction DM(s) sent")


def main():
    if len(sys.argv) < 2:
        print(__doc__); sys.exit(1)
    days = int(sys.argv[1]); by = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("--") else None
    want_dm = "--dm" in sys.argv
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
    if want_dm:
        asyncio.run(send_dms(fixed, subs, days))


main()
