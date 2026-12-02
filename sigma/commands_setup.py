"""sigma.commands_setup - the /setup group: what an analyst types. Everything after posting happens on the card.

    /setup futures    post a futures setup
    /setup spot       post a spot play
    /setup edit       card-field typos - the rare fields; the common ones are in Manage > Edit
    /setup xpost      share an X post
    /setup referrals  your referral codes

Fills, take profits, stop moves, closes, fixes, tracking and reopen all live behind the Manage
button on the card (sigma.desk) - same service layer (sigma.services.trades), same after-effects
(sigma.actions.commit).
"""
import re
import discord
from discord import app_commands

from sigma.logging_setup import print
from sigma.config import (ANALYST_ROLE_NAME, EDIT_WINDOW_MIN, FRAMEWORKS, PING_ROLE_ID, SPOT_CHANNEL_ID,
                          SPOT_STATUSES, TRADES_CHANNEL_ID, X_FEED_CHANNEL_ID, X_PING_ROLE_ID)
from sigma.core import bot
from sigma.errors import UserError
from sigma.calculations import fix_x_link
from sigma.members import analyst_color_hex, is_analyst, resolve_analyst
from sigma.cards import _ac_label, _ac_sortkey, build_embed, build_spot_embed, jump_url, within_edit_window
from sigma.boards import refresh_board
from sigma.tracker import STATE_LOCK, _with_state_lock
from sigma.services import store
from sigma.services import trades as svc
from sigma import actions

setup = app_commands.Group(name="setup", description="Analyst tools - post setups and plays; manage them from the card", guild_only=True)


# ----------------------------------------------------------------------------- helpers

async def _reply(interaction: discord.Interaction, text: str):
    await interaction.followup.send(text, ephemeral=True)


async def _gate(interaction: discord.Interaction, what="do this") -> bool:
    if not is_analyst(interaction):
        await interaction.response.send_message(f"Only members with the **{ANALYST_ROLE_NAME}** role can {what}.", ephemeral=True)
        return False
    await interaction.response.defer(ephemeral=True)
    return True


def _is_admin(interaction: discord.Interaction) -> bool:
    return bool(interaction.user.guild_permissions.administrator)


def _own(interaction: discord.Interaction, rec: dict):
    if not (_is_admin(interaction) or rec.get("analyst_id") == interaction.user.id):
        raise UserError("Only the analyst who posted this trade (or an admin) can change it.")


def _analyst_ctx(user) -> dict:
    akey, acfg = resolve_analyst(user)
    return {"id": user.id, "name": user.display_name, "avatar": user.display_avatar.url,
            "key": akey, "color": analyst_color_hex(user), "cfg": acfg}


async def _post_card(interaction, rec: dict, channel_id: int, spot: bool, chart, thread_label: str, body_label: str, body: str):
    """Send the card, open its thread, return the message. Shared by futures + spot."""
    channel = bot.get_channel(channel_id)
    if channel is None:
        raise UserError(f"{'Spot' if spot else 'Trades'} channel not found - check the channel id in config.")
    embed = (build_spot_embed if spot else build_embed)(rec)
    files = []
    if chart:
        f = await actions.chart_file(chart)
        files.append(f)
        embed.set_image(url=f"attachment://{f.filename}")
    ctx = _analyst_ctx(interaction.user)
    mention_ids = []
    if PING_ROLE_ID:
        mention_ids.append(PING_ROLE_ID)
    if ctx["cfg"] and ctx["cfg"].get("ping_role_id"):
        mention_ids.append(ctx["cfg"]["ping_role_id"])
    content = None
    allowed = discord.AllowedMentions.none()
    if mention_ids:
        content = " ".join(f"<@&{r}>" for r in mention_ids) + (" New spot play" if spot else " New setup")
        # only the configured ping roles - never a stray @everyone / @here from text the analyst typed
        allowed = discord.AllowedMentions(roles=[discord.Object(id=r) for r in mention_ids], everyone=False, users=False)
    msg = await channel.send(content=content, embed=embed, files=files, allowed_mentions=allowed)
    rec["message_id"] = msg.id
    rec["channel_id"] = channel.id
    try:
        thread = await msg.create_thread(name=thread_label[:100])      # Discord caps thread names at 100
        rec["thread_id"] = thread.id
        if body:
            try:
                await thread.send(f"**{body_label}:** {body[:1900]}")
            except Exception:
                pass
        await actions.thread_controls(store.SPOT if spot else store.FUT, msg.id, rec, thread)
    except discord.HTTPException:
        rec["thread_id"] = None
    return msg, channel



async def _run(interaction, coro):
    """Run a handler body; UserError -> one plain ephemeral line."""
    try:
        await coro
    except UserError as e:
        await _reply(interaction, e.message)


# Fields a validation error can come from, shown in the Fix popup with what was typed (everything else -
# pair, direction, chart, notes, framework... - is kept in the draft untouched).
_FIX_FIELDS = {
    False: [("entry", "Entry", "e.g. 100000"), ("stop", "Stop", "e.g. 97000 or 4h close below 97000"),
            ("targets", "Targets (up to 4)", "e.g. 104000 / 108000"), ("entry2", "Entry 2 (DCA)", "blank = none"),
            ("tp_split", "TP split", "e.g. 50/30/20")],
    True: [("zone", "Buy zone", "e.g. 65 - 52"), ("stop", "Invalidation", "e.g. weekly close below 48"),
           ("targets", "Targets (up to 4)", "e.g. 90 / 120 / 150"), ("avg_entry", "Average entry", "blank = none"),
           ("tp_split", "TP split", "e.g. 30/30/40")],
}


class _FixView(discord.ui.View):
    """One button under the error: opens the popup with the draft's numbers prefilled."""
    def __init__(self, draft: dict, spot: bool, post):
        super().__init__(timeout=900)
        self.draft, self.spot, self.post = draft, spot, post
        b = discord.ui.Button(label="Fix & post", style=discord.ButtonStyle.primary, emoji="\U0001f527")
        b.callback = self.open
        self.add_item(b)

    async def open(self, interaction: discord.Interaction):
        from sigma.desk import Form
        fields = [(k, label, self.draft.get(k) or "", False, ph) for k, label, ph in _FIX_FIELDS[self.spot]]

        async def on_ok(it, vals):
            await it.response.defer(ephemeral=True, thinking=True)
            for k, v in vals.items():
                self.draft[k] = v or None
            await _run_draft(it, self.draft, self.spot, self.post)
        await interaction.response.send_modal(Form(f"Fix & post - {str(self.draft.get('pair') or '').upper()}", fields, on_ok))


async def _run_draft(interaction, draft: dict, spot: bool, post):
    """Post from a draft; on a validation error the draft is kept and the reply carries a Fix & post button,
    so a five-minute form is never retyped over one wrong field."""
    try:
        await post(interaction, draft)
    except UserError as e:
        await interaction.followup.send(f"\u26a0 {e.message}\n-# Your draft is kept - press **Fix & post**, correct the field, done.",
                                        view=_FixView(draft, spot, post), ephemeral=True)


# ----------------------------------------------------------------------------- autocomplete

async def open_any_ac(interaction: discord.Interaction, current: str):
    """Own open trades (admins: everyone's), futures then spot, e.g. 'Scient · ▲ LONG · BTC 4H - ...'."""
    uid = None if _is_admin(interaction) else interaction.user.id
    rows = []
    for kind, key, rec in store.open_records(uid):
        spot = kind == store.SPOT
        label = _ac_label(rec, spot=spot)
        if current.lower() in label.lower():
            rows.append((_ac_sortkey(rec, spot=spot, uid=interaction.user.id), label, store.make_id(kind, key)))
    rows.sort(key=lambda r: r[0])
    return [app_commands.Choice(name=lbl[:100], value=val) for _, lbl, val in rows[:25]]


# ----------------------------------------------------------------------------- new trades

async def framework_ac(interaction: discord.Interaction, current: str):
    """Framework picker - autocomplete keeps the /setup group well under Discord's 8000-char cap."""
    cur = current.lower()
    return [app_commands.Choice(name=f, value=f) for f in FRAMEWORKS if cur in f.lower()][:25]


def _framework_value(text):
    """Typed framework -> canonical name(s). 'A + B' allowed. Blank stays blank."""
    if text is None:
        return None
    t = str(text).strip()
    if not t:
        return ""
    out = []
    for part in re.split(r"\s*\+\s*", t):
        hit = next((f for f in FRAMEWORKS if f.lower() == part.lower()), None)
        if hit is None:
            raise UserError(f"Unknown framework `{part}` - pick from the list (two: `A + B`).")
        out.append(hit)
    return " + ".join(out[:2])


def _frameworks_list(value):
    return [p for p in (value or "").split(" + ") if p]


@setup.command(name="futures", description="Post a futures setup")
@app_commands.describe(
    pair="Pair, e.g. BTC or BTC/USDT",
    direction="Long or Short",
    entry_type="Limit / Market / DCA (two entries - give entry2)",
    entry="Entry price. For DCA this is Entry 1",
    stop="Stop - a number (63000) or a condition (4h close below 63000)",
    targets="Take-profit prices, up to 4, e.g. 104000 / 108000 / 112000",
    entry2="DCA only - Entry 2 price",
    entry_split="DCA only - size split, e.g. 20/80 - blank = 50/50",
    tp_split="Planned % per TP, e.g. 25/50/25 - blank = give pct on each TP",
    risk="Account risk %, just the number - blank = 1",
    timeframe="Setup timeframe, e.g. 4H",
    framework="Framework - pick from the list; two: A + B",
    context="One line of specifics, shown on the card",
    chart="Chart image",
    notes="Reasoning - posted in the thread, not on the card",
)
@app_commands.choices(
    direction=[app_commands.Choice(name="Long", value="LONG"), app_commands.Choice(name="Short", value="SHORT")],
    entry_type=[
        app_commands.Choice(name="Limit - one order, fills when price gets there", value="LIMIT"),
        app_commands.Choice(name="Market - filled now", value="MARKET"),
        app_commands.Choice(name="DCA - two entries, fill entry2 (and entry_split)", value="DCA"),
    ],
)
@app_commands.autocomplete(framework=framework_ac)
async def setup_futures(interaction: discord.Interaction, pair: str, direction: app_commands.Choice[str],
                        entry_type: app_commands.Choice[str], entry: str, stop: str, targets: str,
                        entry2: str = None, entry_split: str = None, tp_split: str = None,
                        risk: str = None, timeframe: str = None, framework: str = None, context: str = None,
                        chart: discord.Attachment = None, notes: str = None):
    if not await _gate(interaction, "post setups"):
        return
    draft = {"pair": pair, "direction": direction.value, "entry_type": entry_type.value, "entry": entry, "stop": stop,
             "targets": targets, "entry2": entry2, "entry_split": entry_split, "tp_split": tp_split, "risk": risk,
             "timeframe": timeframe, "framework": framework, "context": context, "chart": chart, "notes": notes}
    await _run_draft(interaction, draft, False, _post_futures)


@setup.command(name="quick", description="Post a futures setup fast - pair, entry, stop, risk. Targets and the rest from Manage > Edit")
@app_commands.describe(
    pair="Pair, e.g. BTC",
    entry="Entry price",
    stop="Stop price (or a condition, e.g. 4h close below 63000)",
    risk="Account risk %, just the number - blank = 1",
    entry_type="Limit (default) or Market - filled now",
    chart="Chart image",
    notes="Optional reasoning - posted in the thread",
)
@app_commands.choices(entry_type=[app_commands.Choice(name="Limit", value="LIMIT"), app_commands.Choice(name="Market - filled now", value="MARKET")])
async def setup_quick(interaction: discord.Interaction, pair: str, entry: str, stop: str, risk: str = None,
                      entry_type: app_commands.Choice[str] = None, chart: discord.Attachment = None, notes: str = None):
    """Direction comes from the numbers: stop below entry = long, above = short. No targets yet - the card says so."""
    if not await _gate(interaction, "post setups"):
        return
    from sigma.calculations import first_num
    from sigma.services.trades import parse_sl
    e, s = first_num(entry), parse_sl(stop)[0]
    if e is None or s is None:
        await _reply(interaction, "Entry and stop both need a price - e.g. `entry: 64200` `stop: 62800`.")
        return
    if float(s) == float(e):
        await _reply(interaction, "Stop and entry are the same price.")
        return
    draft = {"pair": pair, "direction": "LONG" if float(s) < float(e) else "SHORT", "entry_type": (entry_type.value if entry_type else "LIMIT"),
             "entry": entry, "stop": stop, "targets": None, "entry2": None, "entry_split": None, "tp_split": None, "risk": risk,
             "timeframe": None, "framework": None, "context": None, "chart": chart, "notes": notes, "quick": True}
    await _run_draft(interaction, draft, False, _post_futures)


async def _post_futures(interaction, d: dict):
    """Validate + post a futures setup from a draft dict (slash command, /setup quick or the Fix popup)."""
    if d["entry_type"] != "DCA" and d.get("entry2"):
        d["entry_type"] = "DCA"                                # entry2 given -> it's a DCA setup, no need to block on the label
    tps = actions.parse_targets(d.get("targets"), 4)
    if not tps and not d.get("quick"):
        raise UserError("Give at least one target.")
    tps += [None] * (4 - len(tps))
    rec = svc.build_futures(
        analyst=_analyst_ctx(interaction.user), pair=d["pair"], direction=d["direction"], entry=d["entry"], stop=d["stop"],
        tp1=tps[0], tp2=tps[1], tp3=tps[2], tp4=tps[3], tp_split=d.get("tp_split"),
        entry_type=d["entry_type"], entry2=d.get("entry2"), entry_split=d.get("entry_split"),
        risk=d.get("risk") or "1", timeframe=d.get("timeframe"),
        frameworks=_frameworks_list(_framework_value(d.get("framework"))), context=d.get("context"), notes=d.get("notes"))
    pair, notes, chart = d["pair"], d.get("notes"), d.get("chart")
    msg, channel = await _post_card(interaction, rec, TRADES_CHANNEL_ID, False, chart,
                                    f"{pair.upper()} {d['direction']} - {interaction.user.display_name}", "Reasoning", notes)
    try:
        await msg.edit(view=actions.card_view(store.FUT, msg.id))
        rec["card_view"] = 2
    except Exception as ex:
        print(f"[setup] card buttons attach failed: {ex}", flush=True)
    async with STATE_LOCK:                                     # the tracker holds a loaded dict across awaits - never save around it
        data = store.load(store.FUT)
        data[str(msg.id)] = rec
        store.save(store.FUT, data)
    await refresh_board()
    await _reply(interaction, f"Setup posted in {channel.mention} ({msg.jump_url}) - press **Manage** on the card for everything after this."
                 + ("\nNo targets on it yet - **Manage > Edit > Targets** when you have them." if d.get("quick") and not tps[0] else ""))


@setup.command(name="spot", description="Post a spot play - buy zone, targets, invalidation")
@app_commands.describe(
    pair="Coin, e.g. SOL or AAVE - no /USDT needed",
    zone="Buy zone, top to bottom, e.g. 65 - 52",
    targets="Take-profit prices, up to 4, e.g. 90 / 120 / 150",
    stop="Invalidation - level that kills the thesis, e.g. Weekly close below 48. R is measured from it",
    tp_split="Planned % to sell at each target, e.g. 30/30/40 - under 100 leaves a moonbag",
    avg_entry="Average entry so far - give it if you're already partly or fully in",
    play_type="Blank = Fresh, or Scaling when avg_entry is given. Filled = position built",
    allocation="Suggested portfolio allocation %, just the number",
    horizon="Expected hold, e.g. 3-6 months",
    chart="Chart image",
    notes="Thesis - posted in the play thread",
)
@app_commands.choices(play_type=[
    app_commands.Choice(name="Fresh - zone posted, buying starts now", value="FRESH"),
    app_commands.Choice(name="Scaling - partially filled, still bidding the zone", value="SCALING"),
    app_commands.Choice(name="Filled - position built, now holding", value="FILLED"),
])
async def setup_spot(interaction: discord.Interaction, pair: str, zone: str, targets: str, stop: str = None,
                     tp_split: str = None, avg_entry: str = None, play_type: app_commands.Choice[str] = None,
                     allocation: str = None, horizon: str = None, chart: discord.Attachment = None, notes: str = None):
    if not await _gate(interaction, "post plays"):
        return
    draft = {"pair": pair, "zone": zone, "targets": targets, "stop": stop, "tp_split": tp_split, "avg_entry": avg_entry,
             "play_type": (play_type.value if play_type else None), "allocation": allocation, "horizon": horizon,
             "chart": chart, "notes": notes}
    await _run_draft(interaction, draft, True, _post_spot)


async def _post_spot(interaction, d: dict):
    """Validate + post a spot play from a draft dict (slash command or the Fix popup)."""
    tps = actions.parse_targets(d.get("targets"), 4)
    if not tps:
        raise UserError("Give at least one target.")
    tps += [None] * (4 - len(tps))
    rec = svc.build_spot(analyst=_analyst_ctx(interaction.user), pair=d["pair"], zone=d["zone"], tp1=tps[0], tp2=tps[1],
                         tp3=tps[2], tp4=tps[3], tp_split=d.get("tp_split"), stop=d.get("stop"), avg_entry=d.get("avg_entry"),
                         play_type=d.get("play_type"), allocation=d.get("allocation"), horizon=d.get("horizon"), notes=d.get("notes"))
    pair, notes, chart = d["pair"], d.get("notes"), d.get("chart")
    msg, channel = await _post_card(interaction, rec, SPOT_CHANNEL_ID, True, chart,
                                    f"{pair.upper()} SPOT - {interaction.user.display_name}", "Thesis", notes)
    try:
        await msg.edit(view=actions.card_view(store.SPOT, msg.id))
        rec["card_view"] = 2
    except Exception as ex:
        print(f"[setup] card buttons attach failed: {ex}", flush=True)
    async with STATE_LOCK:
        data = store.load(store.SPOT)
        data[str(msg.id)] = rec
        store.save(store.SPOT, data)
    await refresh_board()
    await _reply(interaction, f"Spot play posted in {channel.mention} ({msg.jump_url}) - press **Manage** on the card for everything after this.")


# ----------------------------------------------------------------------------- edit (rare fields)

@setup.command(name="edit", description="Fix a typo on a posted trade - fill only what changes (common fields: Manage > Edit)")
@app_commands.describe(
    trade="Pick the trade",
    pair="Pair",
    direction="Long / Short - futures",
    entry_type="Market / Limit - futures",
    entry="Entry price (futures) or buy zone (spot)",
    entry2="Entry 2 price - futures DCA",
    entry_split="DCA size split e.g. 20/80 - a space clears it",
    stop="Stop (futures) or invalidation (spot) - this is the posted stop, R follows it",
    targets="Take-profit prices, e.g. 104000 / 108000 - replaces the list",
    tp_split="Planned % per TP e.g. 25/50/25 - a space clears it",
    risk="Risk % (futures) or allocation % (spot)",
    timeframe="Timeframe - futures",
    framework="Framework - futures, pick from the list; two: A + B",
    context="Setup context line - futures",
    avg_entry="Spot: set the average entry by hand",
    horizon="Spot: expected hold, e.g. 3-6 months",
    status="Spot: phase, if the auto status is wrong",
    chart="Replacement chart image",
    notes="Reasoning / thesis - posted in the thread",
)
@app_commands.choices(
    direction=[app_commands.Choice(name="Long", value="LONG"), app_commands.Choice(name="Short", value="SHORT")],
    entry_type=[app_commands.Choice(name="Market - filled now", value="MARKET"), app_commands.Choice(name="Limit", value="LIMIT")],
    status=[app_commands.Choice(name=s.capitalize(), value=s) for s in SPOT_STATUSES],
)
@app_commands.autocomplete(trade=open_any_ac, framework=framework_ac)
@_with_state_lock
async def setup_edit(interaction: discord.Interaction, trade: str, pair: str = None, direction: app_commands.Choice[str] = None,
                     entry_type: app_commands.Choice[str] = None, entry: str = None, entry2: str = None, entry_split: str = None,
                     stop: str = None, targets: str = None, tp_split: str = None, risk: str = None, timeframe: str = None,
                     framework: str = None, context: str = None, avg_entry: str = None, horizon: str = None,
                     status: app_commands.Choice[str] = None, chart: discord.Attachment = None, notes: str = None):
    if not await _gate(interaction):
        return

    async def body():
        kind, key, rec, data = store.find(trade)
        _own(interaction, rec)
        spot = kind == store.SPOT
        fw = _framework_value(framework)
        fws = _frameworks_list(fw) if fw else ([] if fw == "" else None)
        fields = {"pair": pair, "direction": direction.value if direction else None,
                  "entry_type": entry_type.value if entry_type else None, "entry": entry, "entry2": entry2,
                  "entry_split": entry_split, "stop": stop, "risk": risk,
                  "tp_split": tp_split, "timeframe": timeframe,
                  "framework": (fws[0] if fws else ("" if fws == [] else None)),
                  "framework2": (fws[1] if fws and len(fws) > 1 else None), "context": context,
                  "avg_entry": avg_entry, "horizon": horizon, "status": status.value if status else None, "chart": chart, "notes": notes}
        if targets is not None:
            n = 4
            tl = actions.parse_targets(targets, n)
            for i in range(n):
                fields[f"tp{i + 1}"] = tl[i] if i < len(tl) else ""
        if chart is not None and not (chart.content_type or "").startswith("image/"):
            raise UserError("The chart must be an image (PNG / JPG).")
        state_only = {k for k, v in fields.items() if v is not None} <= {"avg_entry", "status", "notes", "horizon"}
        if not _is_admin(interaction) and not state_only and not within_edit_window(rec):
            raise UserError(f"Edit window ({EDIT_WINDOW_MIN // 60}h) has passed. Log what happened from **Manage** on the card, or ask an admin.")
        changes = svc.edit(kind, rec, fields)
        data[key] = rec
        store.save(kind, data)
        channel = bot.get_channel(rec["channel_id"])
        try:
            msg = await channel.fetch_message(rec["message_id"])
        except Exception:
            raise UserError("Original message not found - it may have been deleted.")
        builder = build_spot_embed if spot else build_embed
        if chart is not None:
            f = await actions.chart_file(chart)
            embed = builder(rec)
            embed.set_image(url=f"attachment://{f.filename}")
            await msg.edit(embed=embed, attachments=[f])
        elif msg.attachments:
            att = msg.attachments[0]
            embed = builder(rec)
            embed.set_image(url=f"attachment://{att.filename}")
            await msg.edit(embed=embed, attachments=list(msg.attachments))
        else:
            await msg.edit(embed=builder(rec))
        await refresh_board()
        changed_txt = ", ".join(changes)
        from sigma.cards import thread_note
        await thread_note(rec, f"**Edited** - corrected: {changed_txt}")
        if notes is not None:
            await thread_note(rec, f"**{'Thesis' if spot else 'Reasoning'} (updated):** {notes[:1900]}")
        await _reply(interaction, f"Updated ({changed_txt}). {jump_url(rec)}")
    await _run(interaction, body())


# ----------------------------------------------------------------------------- xpost / referrals

@setup.command(name="xpost", description="Share an X post into the X feed channel")
@app_commands.describe(link="X/Twitter post URL", comment="Optional intro text")
async def setup_xpost(interaction: discord.Interaction, link: str, comment: str = None):
    if not await _gate(interaction, "share X posts"):
        return

    async def body():
        if not X_FEED_CHANNEL_ID:
            raise UserError("X feed channel not set.")
        channel = bot.get_channel(X_FEED_CHANNEL_ID)
        if channel is None:
            raise UserError("X feed channel not found.")
        if not re.match(r"https?://(www\.|mobile\.|m\.)?(twitter|x|fxtwitter|vxtwitter|nitter)\.com/", link.strip(), flags=re.I):
            raise UserError("That doesn't look like an X/Twitter post link.")
        fixed = fix_x_link(link)
        parts = []
        allowed = discord.AllowedMentions.none()
        if X_PING_ROLE_ID:
            parts.append(f"<@&{X_PING_ROLE_ID}>")
            # just the X ping role - a comment containing @everyone must not ping
            allowed = discord.AllowedMentions(roles=[discord.Object(id=X_PING_ROLE_ID)], everyone=False, users=False)
        if comment:
            parts.append(comment[:1900])
        parts.append(fixed)
        msg = await channel.send(content="\n".join(parts), allowed_mentions=allowed)
        await _reply(interaction, f"Posted to {channel.mention} ({msg.jump_url})")
    await _run(interaction, body())


@setup.command(name="referrals", description="Your referral codes - members brought, revenue, what you're owed")
async def setup_referrals(interaction: discord.Interaction):
    if not await _gate(interaction, "see referrals"):
        return
    from sigma.services import plans as plansvc
    from sigma.storage import load_payments
    st = load_payments()
    mine = [c for c, r in plansvc.promos().items() if r.get("owner_id") == interaction.user.id]
    summ = plansvc.referral_summary(st, interaction.user.id).get(interaction.user.id)
    if not mine and not summ:
        await _reply(interaction, "No referral code is set up for you yet - ask an admin for one.")
        return
    e = discord.Embed(title="Your referrals", color=discord.Color.gold())
    e.add_field(name="Codes", value=", ".join(f"`{c}`" for c in mine) or "-", inline=False)
    if summ:
        e.add_field(name="Members brought", value=str(summ["members"]), inline=True)
        e.add_field(name="Revenue", value=f"${summ['usd']:,.0f}", inline=True)
        e.add_field(name="Your share", value=f"owed ${summ['owed']:,.2f} · paid ${summ['settled']:,.2f}", inline=True)
    else:
        e.description = "No payments with your code yet."
    await interaction.followup.send(embed=e, ephemeral=True)


bot.tree.add_command(setup)
