#!/usr/bin/env python3
"""Pre-deploy self-check for scient_trades_bot.py.
Run on the VPS from the bot folder BEFORE restarting the service:
    SCIENT_BOT_TOKEN=x python3 bot_selfcheck.py
Loads the whole module with bot.run stubbed, registers every command, and runs the money-math /
data-safety tests. Exit code 0 = safe to restart. Anything else = do NOT restart, read the output.
"""
import sys, json, importlib, os, tempfile
from pathlib import Path
os.environ.setdefault("SCIENT_BOT_TOKEN", "x")
import discord.ext.commands as commands
commands.Bot.run = lambda self, *a, **k: None
out = sys.__stdout__
ok = fail = 0
def check(name, cond, detail=""):
    global ok, fail
    ok += bool(cond); fail += (not cond)
    out.write(f"  {'PASS' if cond else 'FAIL'}  {name} {detail}\n")

try:
    m = importlib.import_module("scient_trades_bot")
except Exception as e:
    out.write(f"FAIL  module did not load: {e}\n"); sys.exit(2)
cmds = m.bot.tree.get_commands()
out.write(f"module loaded - {len(cmds)} commands\n")
names = {c.name for c in cmds}
for must in ("open", "recent", "stats", "results", "help", "setup", "admin"):
    check(f"command /{must}", must in names)
def _group(nm):
    g = next((c for c in cmds if c.name == nm), None)
    return {s.name for s in getattr(g, "commands", []) or []}
check("/setup subcommands", _group("setup") == {"futures","quick","spot","edit","xpost","referrals"}, str(sorted(_group("setup"))))
check("/admin subcommands", _group("admin") >= {"health","terminal_check","board","results","override","recap","tg","panel","desk","import","gift"}, str(sorted(_group("admin"))))
_adm = next((c for c in cmds if c.name == "admin"), None)
check("/admin hidden from members", _adm is not None and _adm.default_permissions is not None and _adm.default_permissions.administrator)
_aliases = [c.name for c in cmds if (getattr(c, "extras", None) or {}).get("moved")]
check("old admin names kept as aliases (one release)", len(_aliases) == 4, f"({len(_aliases)})")
_lp = m._loops()
check("all 15 loops registered", len(_lp) == 15, f"({sum(1 for _, _, on in _lp if on)} enabled, {sum(1 for _, _, on in _lp if not on)} off by config)")
# Discord hard limits - a single violation makes the WHOLE command sync fail on boot
def _walk_cmds(cmds):
    for c in cmds:
        yield c
        for sub in getattr(c, "commands", []) or []:
            yield sub
lim_bad = []
for c in _walk_cmds(cmds):
    if len(c.name) > 32: lim_bad.append(f"/{c.name} name>32")
    if len(c.description or "") > 100: lim_bad.append(f"/{c.name} description {len(c.description)}>100")
    for prm in getattr(c, "parameters", []) or []:
        if len(prm.description or "") > 100: lim_bad.append(f"/{c.name} param {prm.name} desc {len(prm.description)}>100")
        for ch in getattr(prm, "choices", []) or []:
            if len(ch.name) > 100: lim_bad.append(f"/{c.name} choice '{ch.name[:30]}...' >100")
        if len(getattr(prm, "choices", []) or []) > 25: lim_bad.append(f"/{c.name} param {prm.name} >25 choices")
    if len(getattr(c, "parameters", []) or []) > 25: lim_bad.append(f"/{c.name} >25 params")
check("Discord limits (names/descriptions/choices)", not lim_bad, ("; ".join(lim_bad[:5]) if lim_bad else ""))
check("command count <= 100", len(cmds) <= 100, f"({len(cmds)})")
# 8000-char cap per top-level command (names + descriptions + choice names/values, subcommands included)
def _cmd_size(d):
    n = len(d.get("name") or "") + len(d.get("description") or "")
    n += sum(_cmd_size(o) for o in (d.get("options") or []))
    n += sum(len(str(ch.get("name", ""))) + len(str(ch.get("value", ""))) for ch in (d.get("choices") or []))
    return n
_sizes = {c.name: _cmd_size(c.to_dict(m.bot.tree)) for c in cmds}
_too_big = {k: v for k, v in _sizes.items() if v > 7600}
check("every command under Discord's 8000-char cap (7600 with headroom)", not _too_big,
      ", ".join(f"/{k}={v}" for k, v in _too_big.items()) or f"largest: /{max(_sizes, key=_sizes.get)}={max(_sizes.values())}")


t = {"direction":"LONG","entry":"100","sl":"95","fills":[{"price":110,"pct":50,"label":"TP1"}]}
ae, r = m.finalize_close(t, 120); check("R math long partial+close", abs(ae-115)<1e-9 and abs(r-3.0)<1e-9)
ae, r = m.finalize_close({"direction":"SHORT","entry":"100","sl":"105","fills":[]}, 90); check("R math short", abs(r-2.0)<1e-9)
p = {"t1":"2.05","t2":"5.4","t3":"8.4","tp_split":[],"avg_entry":"1.65",
     "sells":[{"pct":10,"price":2.26},{"pct":10,"price":3.14}],"t1_hit":True,"t2_hit":True,"t3_hit":True}
m._sync_tp_flags(p, spot=True); check("unified TP ledger", not p["t3_hit"] and p["t2_hit"])
# service layer: close grades itself
from sigma.services import trades as _svc
_t = {"direction":"LONG","entry":"100","sl":"95","fills":[],"closed":False}
_o = _svc.close("fut", _t, "110"); check("service close grades WIN", _t["result"] == "WIN" and abs(_t["result_r"] - 2.0) < 1e-9 and _o.closed)
_t = {"direction":"LONG","entry":"100","sl":"95","fills":[],"closed":False}
_svc.close("fut", _t, "100.1"); check("service close grades BE band", _t["result"] == "BE")
_p = {"kind":"spot","avg_entry":"10","invalidation":"8","sells":[],"buys":[{"price":10,"pct":None}],"t1":"14","t1_hit":False,"closed":False}
_svc.close("spot", _p, "12"); check("service spot close R", _p["result"] == "WIN" and abs(_p["result_r"] - 1.0) < 1e-9)

tf = Path(tempfile.mkdtemp()) / "t.json"
m._save(tf, {"a":1}); m._save(tf, {"a":2}); tf.write_text("{corrupt")
check("corrupt file served from .bak and restored", m._load(tf) == {"a":1} and json.loads(tf.read_text()) == {"a":1})
# no .bak to fall back on -> writes are refused until a human looks
uf = tf.parent / "u.json"; uf.write_text("{corrupt"); m._load(uf)
refused = False
try: m._save(uf, {"a":3})
except RuntimeError: refused = True
check("save refused on corrupt file without .bak", refused)
m._CORRUPT.discard(str(uf))

# every live data file on this box must parse - one bad file wedges every save to it
_root = Path(__file__).resolve().parent
for pth in sorted(_root.glob("*.json")):
    try: json.loads(pth.read_text()); check(f"data file {pth.name} parses", True, f"({pth.stat().st_size//1024} KB)")
    except Exception as e: check(f"data file {pth.name} parses", False, str(e))
# .env essentials (config has already loaded .env into the environment, so systemd Environment= counts too)
if (_root / ".env").exists():
    check(".env has SIGMA_SOL_WALLET", bool((os.getenv("SIGMA_SOL_WALLET") or "").strip()))
    check(".env has SIGMA_OPS_CHANNEL_ID or SIGMA_MODLOG_CHANNEL_ID", bool(m.OPS_CHANNEL_ID or m.MOD_LOG_CHANNEL_ID))
else:
    out.write("  SKIP  .env checks (no .env on this box)\n")
out.write(f"\n{ok} passed, {fail} failed -> {'SAFE TO RESTART' if fail == 0 else 'DO NOT RESTART'}\n")
sys.exit(0 if fail == 0 else 1)
