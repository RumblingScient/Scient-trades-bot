"""sigma.commands_admin - the /admin group. Hidden from members (default_permissions = administrator).

    /admin health [view]        bot / results board / news wire
    /admin terminal_check       smoke-test every terminal data source
    /admin board                rebuild the open-positions board
    /admin results action       sync | rebuild
    /admin override ...         correct a wrongly closed trade
    /admin recap kind [days]    week | month | journal
    /admin tg action [text]     brief | digest | custom
    /admin panel kind           follow | help | pay
    /admin desk                 members · plans · promos · payouts (one panel, sigma.admin_desk)
    /admin import               old Payment Bot members (CSV / log scan / apply)

The bodies stay in the modules they belong to (health, results, recaps, telegram, members ...);
this module only builds the tree. Each body still checks administrator itself, so nothing here
can be reached by a non-admin even if Discord's permission overrides are misconfigured.
"""
import discord
from discord import app_commands
from datetime import datetime

from sigma.core import bot
from sigma.health import health_cmd
from sigma.commands_terminal import terminal_check_cmd
from sigma.commands_trades import board_cmd
from sigma.results import results_rebuild_cmd, results_override_cmd, results_sync_cmd
from sigma.recaps import journal_month_cmd, recap_now_cmd, results_debug_cmd, recap_month_cmd
from sigma.telegram import tg_send_cmd
from sigma.news import news_status
from sigma.members import setup_follow_panel
from sigma.commands_help import setup_help_panel
from sigma.config import SOL_WALLET
from sigma.payments import post_panel, refresh_panel, mod_log
from sigma.services import plans as plansvc
from sigma.errors import UserError

admin = app_commands.Group(
    name="admin",
    description="Admin tools - health, results board, recaps, Telegram, subscriptions",
    guild_only=True,
    default_permissions=discord.Permissions(administrator=True),
)


def _sub(name: str, description: str, callback):
    """Register an existing (decorated) coroutine as /admin <name> without touching its body."""
    admin.add_command(app_commands.Command(name=name, description=description, callback=callback))


@admin.command(name="health", description="Bot health - loops, feed, data files, errors. Or the results board / news wire")
@app_commands.describe(view="Blank = the bot. Results = why the board isn't updating. News = the news wire")
@app_commands.choices(view=[
    app_commands.Choice(name="Bot - loops, feeds, data, errors", value="bot"),
    app_commands.Choice(name="Results board - watcher, pending, permissions", value="results"),
    app_commands.Choice(name="News wire - connection and last message", value="news"),
])
async def admin_health(interaction: discord.Interaction, view: app_commands.Choice[str] = None):
    v = view.value if view else "bot"
    if v == "results":
        await results_debug_cmd(interaction)
    elif v == "news":
        await news_status(interaction)
    else:
        await health_cmd(interaction)


_sub("terminal_check", "Smoke-test every data source the terminal depends on", terminal_check_cmd)
_sub("board", "Rebuild the open-positions board", board_cmd)


@admin.command(name="results", description="Results board maintenance - sync missed closes, or wipe and rebuild")
@app_commands.describe(action="Sync = post any closed trades the board missed. Rebuild = wipe and re-post everything")
@app_commands.choices(action=[
    app_commands.Choice(name="Sync - post whatever the board missed", value="sync"),
    app_commands.Choice(name="Rebuild - wipe the board and re-post the full log", value="rebuild"),
])
async def admin_results(interaction: discord.Interaction, action: app_commands.Choice[str]):
    if action.value == "rebuild":
        await results_rebuild_cmd(interaction)
    else:
        await results_sync_cmd(interaction)


_sub("override", "Fix a wrongly closed trade - journal, original card and board all update", results_override_cmd)


@admin.command(name="recap", description="Post a recap now - weekly image, monthly recap, or per-analyst journal cards")
@app_commands.describe(kind="Which recap", days="Month / journal: last N days instead of the last complete month")
@app_commands.choices(kind=[
    app_commands.Choice(name="Week - the weekly recap image", value="week"),
    app_commands.Choice(name="Month - server monthly recap", value="month"),
    app_commands.Choice(name="Journal - one card per analyst", value="journal"),
])
async def admin_recap(interaction: discord.Interaction, kind: app_commands.Choice[str], days: int = 0):
    if kind.value == "week":
        await recap_now_cmd(interaction)
    elif kind.value == "journal":
        await journal_month_cmd(interaction, days=days)
    else:
        await recap_month_cmd(interaction, days=(days or 30))


_sub("tg", "Send an update to Telegram now - daily brief, news digest, or a custom message", tg_send_cmd)


@admin.command(name="panel", description="Post a pinned panel in this channel - follow buttons, command guide, or the payment plans")
@app_commands.describe(kind="Which panel")
@app_commands.choices(kind=[
    app_commands.Choice(name="Follow - analyst ping buttons", value="follow"),
    app_commands.Choice(name="Help - the public command guide", value="help"),
    app_commands.Choice(name="Pay - plan dropdown for #join-via-payment", value="pay"),
])
async def admin_panel(interaction: discord.Interaction, kind: app_commands.Choice[str]):
    if kind.value == "help":
        await setup_help_panel(interaction)
    elif kind.value == "pay":
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Admins only.", ephemeral=True)
            return
        if not SOL_WALLET:
            await interaction.response.send_message("Set `SIGMA_SOL_WALLET` in .env first - the panel would hand out an empty address.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await post_panel(interaction.channel)
        await interaction.followup.send("Payment panel posted and pinned.", ephemeral=True)
    else:
        await setup_follow_panel(interaction)


@admin.command(name="desk", description="Members, plans, promos and payouts - one private panel")
async def admin_desk(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("Admins only.", ephemeral=True)
        return
    from sigma.admin_desk import open_admin_desk
    await open_admin_desk(interaction)


def _admin_only(interaction) -> bool:
    return bool(interaction.user.guild_permissions.administrator)


@admin.command(name="import", description="Bring the old Payment Bot's members into this bot - CSV or log scan, then apply")
@app_commands.describe(action="CSV = preview from the old bot's export. Scan = from #logs + audit log. Apply = create the records",
                       file="CSV: the old bot's subscriber export",
                       channel="Scan: the channel the old bot logged to (blank = the mod-log channel)")
@app_commands.choices(action=[
    app_commands.Choice(name="CSV - preview from the old bot's subscriber export (attach file)", value="csv"),
    app_commands.Choice(name="Scan - preview from the logs channel + audit log", value="scan"),
    app_commands.Choice(name="Apply - import everything from the last preview", value="apply"),
])
async def admin_import(interaction: discord.Interaction, action: app_commands.Choice[str], file: discord.Attachment = None,
                       channel: discord.TextChannel = None):
    if not _admin_only(interaction):
        await interaction.response.send_message("Admins only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    from sigma.payments import scan_old_bot, import_preview_embed, apply_import, parse_csv_export
    from sigma.config import MOD_LOG_CHANNEL_ID
    if action.value == "csv":
        if file is None:
            await interaction.followup.send("Attach the CSV with `file`.", ephemeral=True)
            return
        raw = await file.read()
        res = parse_csv_export(raw.decode("utf-8-sig", errors="replace"))
        if not res["rows"] and not res["lapsed"]:
            await interaction.followup.send("Couldn't read any members from that file - is it the old bot's subscriber export?", ephemeral=True)
            return
        await interaction.followup.send(embed=import_preview_embed(res), ephemeral=True)
        return
    if action.value == "scan":
        ch = channel or (interaction.guild.get_channel(MOD_LOG_CHANNEL_ID) if MOD_LOG_CHANNEL_ID else None)
        if ch is None:
            await interaction.followup.send("Give `channel` - the one the old bot logged to.", ephemeral=True)
            return
        res = await scan_old_bot(interaction.guild, ch)
        if not res["rows"] and not res["skipped"]:
            await interaction.followup.send("Everyone with the Pro role already has a record - nothing to import.", ephemeral=True)
            return
        await interaction.followup.send(embed=import_preview_embed(res), ephemeral=True)
        return
    done, skipped, archived = await apply_import(by=interaction.user.display_name)
    await mod_log(f"**Import** by {interaction.user.display_name}: {done} member(s) imported, {skipped} skipped, {archived} expired archived")
    await interaction.followup.send(f"Imported **{done}** member(s), skipped {skipped} (expired / no plan / failed - see mod-log), "
                                    f"archived {archived} expired for revenue history. "
                                    f"Open `/admin desk` -> Unrecorded to see what's left.", ephemeral=True)


class _GiftConfirm(discord.ui.View):
    """One click to apply, so a mistyped number never hits 100 members."""
    def __init__(self, days: int, note: str, dm: bool, count: int, actor):
        super().__init__(timeout=120)
        self.days, self.note, self.dm, self.count, self.actor = days, note, dm, count, actor
        self.done = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.actor.id

    @discord.ui.button(label="Gift to everyone", style=discord.ButtonStyle.success)
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.done:                                          # the DM loop takes a while - a second click must not re-apply
            await interaction.response.send_message("Already applied.", ephemeral=True)
            return
        self.done = True
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(content=f"Applying +{self.days} days to {self.count} member(s)...", view=self)
        from sigma.services import subs as subsvc
        from sigma.storage import load_subs, save_subs, SUBS_LOCK
        async with SUBS_LOCK:
            subs = load_subs()
            done = subsvc.gift_all(subs, self.days, by=self.actor.display_name, note=self.note)
            save_subs(subs)
        sent = 0
        if self.dm:
            for uid in done:
                try:
                    u = bot.get_user(int(uid)) or await bot.fetch_user(int(uid))
                    rec = subs[uid]
                    exp = subsvc.expiry(rec)
                    await u.send(f"Sigma Pro - **{self.days} days added** to your membership as a gift"
                                 + (f": {self.note}" if self.note else ".")
                                 + (f"\nNew expiry: **{exp:%d %b %Y}**" if exp else ""))
                    sent += 1
                except Exception:
                    pass
        await mod_log(f"**Gift** by {self.actor.display_name}: +{self.days} days to {len(done)} active member(s)"
                      + (f" - {self.note}" if self.note else "") + (f" - {sent} DM(s) sent" if self.dm else ""))
        self.stop()
        await interaction.edit_original_response(content=f"Done - **+{self.days} days** for **{len(done)}** member(s)"
                                                 + (f", {sent} DMs sent" if self.dm else "") + ".", view=None, embed=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled - nothing changed.", view=None, embed=None)


@admin.command(name="gift", description="Add days to EVERY active Pro membership at once - e.g. a 2-month gift to all members")
@app_commands.describe(days="Days to add to everyone (60 = two months)", note="Why - shown in the member DM and the mod-log",
                       dm="Tell each member by DM (default: yes)")
async def admin_gift(interaction: discord.Interaction, days: app_commands.Range[int, 1, 3650], note: str = None, dm: bool = True):
    if not _admin_only(interaction):
        await interaction.response.send_message("Admins only.", ephemeral=True)
        return
    from sigma.services import subs as subsvc
    from sigma.storage import load_subs
    subs = load_subs()
    now = subsvc._now()
    active = [u for u, r in subs.items() if (subsvc.expiry(r) or now) > now and not subsvc.is_lifetime(r)]
    if not active:
        await interaction.response.send_message("No active (non-lifetime) memberships to extend.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"Add **{days} days** to **{len(active)}** active member(s)? Expired and lifetime records are skipped; "
        f"everyone's new expiry = current expiry + {days} days." + (f"\nNote: {note}" if note else "")
        + ("\nEach member gets a DM." if dm else "\nNo DMs."),
        view=_GiftConfirm(days, note or "", dm, len(active), interaction.user), ephemeral=True)


bot.tree.add_command(admin)
