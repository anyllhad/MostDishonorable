"""
death_recap.py - builds deaths.html (Death Recap page) for the Most Dishonorable site.

For every party death in every Mythic+ run found in your combat logs it records:
  - who died, when, and where (boss or trash)
  - the killing blow (ability, who cast it, damage, overkill)
  - the lead-up: every hit in the 10 seconds before, healing received, and the
    player's own last casts (so you can see if a defensive was pressed)

Usage (PowerShell, in C:\\mplus):
    python death_recap.py
    python death_recap.py "D:\\Games\\World of Warcraft\\_retail_\\Logs"
    python death_recap.py --out deaths.html

Standard library only. Parsed logs are cached in death_recap_cache.json, so
re-runs only read new or changed log files.
"""
import argparse
import csv
import glob
import json
import os
import sys
from collections import defaultdict, deque
from datetime import datetime

DEFAULT_LOGS = r"C:\Program Files (x86)\World of Warcraft\_retail_\Logs"
CACHE_FILE = "death_recap_cache.json"
CACHE_VERSION = 5
WINDOW = 10.0          # seconds of lead-up to keep
MAX_HITS = 12          # hits shown per death

SPECS = {
    62: "Arcane Mage", 63: "Fire Mage", 64: "Frost Mage",
    65: "Holy Paladin", 66: "Prot Paladin", 70: "Ret Paladin",
    71: "Arms Warrior", 72: "Fury Warrior", 73: "Prot Warrior",
    102: "Balance Druid", 103: "Feral Druid", 104: "Guardian Druid", 105: "Resto Druid",
    250: "Blood DK", 251: "Frost DK", 252: "Unholy DK",
    253: "BM Hunter", 254: "MM Hunter", 255: "Survival Hunter",
    256: "Disc Priest", 257: "Holy Priest", 258: "Shadow Priest",
    259: "Assassination Rogue", 260: "Outlaw Rogue", 261: "Sub Rogue",
    262: "Ele Shaman", 263: "Enh Shaman", 264: "Resto Shaman",
    265: "Aff Warlock", 266: "Demo Warlock", 267: "Destro Warlock",
    268: "Brewmaster Monk", 269: "Windwalker Monk", 270: "Mistweaver Monk",
    577: "Havoc DH", 581: "Vengeance DH", 1480: "Devourer DH",
    1467: "Devastation Evoker", 1468: "Preservation Evoker", 1473: "Augmentation Evoker",
}

DMG_EVENTS = {"SPELL_DAMAGE", "SPELL_PERIODIC_DAMAGE", "SWING_DAMAGE",
              "RANGE_DAMAGE", "ENVIRONMENTAL_DAMAGE", "SPELL_BUILDING_DAMAGE"}
HEAL_EVENTS = {"SPELL_HEAL", "SPELL_PERIODIC_HEAL"}
WANTED = DMG_EVENTS | HEAL_EVENTS | {
    "UNIT_DIED", "SPELL_CAST_SUCCESS", "SPELL_AURA_APPLIED",
    "CHALLENGE_MODE_START", "CHALLENGE_MODE_END", "ENCOUNTER_START",
    "ENCOUNTER_END", "COMBATANT_INFO"}


def parse_time(stamp):
    # "12/4/2026 20:11:40.656-7"  (timezone suffix is optional)
    d, t = stamp.split(" ", 1)
    for sep in ("-", "+"):
        if sep in t:
            t = t.split(sep, 1)[0]
    return datetime.strptime(d + " " + t, "%m/%d/%Y %H:%M:%S.%f")


def split_fields(rest):
    return next(csv.reader([rest]))


def short(name):
    return name.split("-", 1)[0] if name and name != "nil" else name


def parse_log(path):
    """Return a list of runs (dicts) with their deaths."""
    runs = []
    run = None
    enc = None
    spells = {}    # ability name -> Wowhead spell id
    npcs = {}      # mob/boss name -> Wowhead npc id
    hist = defaultdict(deque)
    sor_until = {}

    def close_run(success, level=None, ms=None, end_dt=None):
        nonlocal run
        if run is None:
            return
        run["status"] = "Completed" if success else "Abandoned"
        if level:
            run["level"] = level
        if ms:
            run["duration"] = ms // 1000
        elif end_dt:
            run["duration"] = int((end_dt - run["_start"]).total_seconds())
        if not success:
            run["duration"] = 0
        del run["_start"]
        del run["_t0"]
        runs.append(run)
        run = None

    def record_death(guid, t, dt, sor=False):
        h = [x for x in hist[guid] if t - x[0] <= WINDOW]
        hist[guid].clear()
        p = run["party"][guid]
        dmg = [x for x in h if x[1] == "dmg"]
        heals = [x for x in h if x[1] == "heal"]
        casts = [x for x in h if x[1] == "cast"]
        # overkill >= 0 marks a lethal hit; the log can show a few in the same
        # instant, so take the first lethal one from the final 2 seconds
        lethal = [x for x in dmg if x[2][3] >= 0 and t - x[0] <= 2]
        kb = lethal[0] if lethal else (dmg[-1] if dmg else None)
        shown = dmg[-MAX_HITS:]
        kbi = next((i for i, x in enumerate(shown) if x is kb), -1)
        top = defaultdict(lambda: [0, 0, set()])
        for x in dmg:
            top[x[2][0]][0] += x[2][2]
            top[x[2][0]][1] += 1
            top[x[2][0]][2].add(x[2][1])
        top = sorted(top.items(), key=lambda kv: -kv[1][0])[:5]
        run["deaths"].append({
            "t": int(t - run["_t0"]),
            "who": p["name"], "spec": p["spec"],
            "where": enc["name"] if enc else "Trash",
            "boss": 1 if enc else 0,
            "sor": 1 if sor else 0,
            "kb": None if not kb else {
                "ab": kb[2][0], "src": kb[2][1], "amt": kb[2][2], "ok": max(kb[2][3], 0)},
            "dmg": sum(x[2][2] for x in dmg),
            "heal": sum(x[2][1] for x in heals),
            "hits": [[round(x[0] - t, 1), x[2][0], x[2][1], x[2][2], max(x[2][3], 0), x[2][4]]
                     for x in shown],
            "kbi": kbi,
            "top": [[k, v[0], v[1], ", ".join(sorted(v[2]))] for k, v in top],
            "casts": [[round(x[0] - t, 1), x[2]] for x in casts][-10:],
        })

    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            pos = line.find("  ")
            if pos < 0:
                continue
            rest = line[pos + 2:].rstrip("\n")
            ev = rest[:rest.find(",")]
            if ev not in WANTED:
                continue
            if run is None and ev != "CHALLENGE_MODE_START":
                continue
            stamp = line[:pos]

            if ev == "CHALLENGE_MODE_START":
                f = split_fields(rest)
                dt = parse_time(stamp)
                if run is not None:              # never got an END: abandoned
                    close_run(False, end_dt=dt)
                run = {"dungeon": f[1], "level": int(f[4]),
                       "date": dt.strftime("%Y-%m-%d %H:%M"),
                       "status": "", "duration": 0, "party": {}, "deaths": [],
                       "bosses": [], "_start": dt, "_t0": dt.timestamp()}
                hist.clear(); sor_until.clear(); enc = None
                continue
            if ev == "COMBATANT_INFO":
                f = rest.split(",[", 1)[0].split(",")
                try:
                    spec = SPECS.get(int(f[-1]), "Spec " + f[-1])
                except ValueError:
                    spec = ""
                run["party"].setdefault(f[1], {"name": "", "spec": spec})["spec"] = spec
                continue
            if ev == "CHALLENGE_MODE_END":
                f = split_fields(rest)
                close_run(f[2] == "1", int(f[3] or 0), int(f[4] or 0), parse_time(stamp))
                enc = None
                continue
            if ev == "ENCOUNTER_START":
                f = split_fields(rest)
                enc = {"name": f[2]}
                continue
            if ev == "ENCOUNTER_END":
                f = split_fields(rest)
                if enc:
                    run["bosses"].append([enc["name"], int(f[5])])
                enc = None
                continue

            if "Player-" not in rest:
                continue
            f = split_fields(rest)
            src, dst = f[1], f[5]
            party = run["party"]
            for g, n in ((src, f[2]), (dst, f[6])):
                if g in party and not party[g]["name"]:
                    party[g]["name"] = short(n)
            dt = parse_time(stamp)
            t = dt.timestamp()

            if ev == "UNIT_DIED":
                if dst in party and sor_until.get(dst, 0) <= t:
                    record_death(dst, t, dt)
                continue
            if ev == "SPELL_AURA_APPLIED":
                # Holy Priests "die" into Spirit of Redemption; the real death is here
                if dst in party and f[10] == "Spirit of Redemption":
                    record_death(dst, t, dt, sor=True)
                    sor_until[dst] = t + 20
                continue
            if ev == "SPELL_CAST_SUCCESS":
                if src in party:
                    hist[src].append((t, "cast", f[10]))
                    spells.setdefault(f[10], f[9])
                    _trim(hist[src], t)
                continue
            if dst not in party:
                continue

            if ev in DMG_EVENTS:
                hp = ""
                if ev.startswith("SWING"):
                    ability, a = "Melee", 9 + 19
                elif ev == "ENVIRONMENTAL_DAMAGE":
                    ability, a = "Environment (" + f[28] + ")", 29
                else:
                    ability, a = f[10], 12 + 19
                    if f[12] == dst:            # advanced info describes the target
                        try:
                            cur, mx = int(f[14]), int(f[15])
                            hp = round(100 * cur / mx) if mx else ""
                        except ValueError:
                            pass
                try:
                    amt, over = int(f[a]), int(f[a + 2])
                except (IndexError, ValueError):
                    continue
                if f[2] == "nil":
                    srcname = "(ground effect)"
                elif src.startswith("Player-"):
                    srcname = short(f[2])
                else:
                    srcname = f[2]
                    if src.startswith(("Creature-", "Vehicle-")):
                        parts = src.split("-")
                        if len(parts) > 5:
                            npcs.setdefault(srcname, parts[5])
                if ability != "Melee" and not ability.startswith("Environment"):
                    spells.setdefault(ability, f[9])
                hist[dst].append((t, "dmg", (ability, srcname, amt, over, hp)))
            elif ev in HEAL_EVENTS:
                try:
                    amt, over = int(f[31]), int(f[33])
                except (IndexError, ValueError):
                    continue
                hist[dst].append((t, "heal", (f[10], amt - over)))
            _trim(hist[dst], t)

    if run is not None:                  # log ended mid-run
        close_run(False)
    for r in runs:
        r["party"] = sorted([p["name"], p["spec"]] for p in r["party"].values() if p["name"])
    return {"runs": runs, "spells": spells, "npcs": npcs}


def _trim(dq, t):
    while dq and t - dq[0][0] > WINDOW + 1:
        dq.popleft()


def load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as fh:
            c = json.load(fh)
        if c.get("version") == CACHE_VERSION:
            return c
    except (OSError, ValueError):
        pass
    return {"version": CACHE_VERSION, "files": {}}


def main():
    ap = argparse.ArgumentParser(description="Build the Death Recap page.")
    ap.add_argument("logs", nargs="?", default=DEFAULT_LOGS, help="WoW Logs folder")
    ap.add_argument("--out", default="deaths.html")
    ap.add_argument("--rescan", action="store_true", help="ignore the cache")
    ap.add_argument("--index", default="index.html",
                    help="main report page to add the Death Recap link to")
    args = ap.parse_args()

    files = sorted(glob.glob(os.path.join(args.logs, "WoWCombatLog*.txt")))
    if not files:
        print(f"Note: no WoWCombatLog*.txt files found in {args.logs}")
    cache = {"version": CACHE_VERSION, "files": {}} if args.rescan else load_cache()
    # keep every log we've ever read, even if WoW or Warcraft Recorder has
    # since deleted the file, so recaps never disappear from the page
    keep = dict(cache["files"])
    for i, path in enumerate(files, 1):
        st = os.stat(path)
        key = os.path.basename(path)
        sig = f"{st.st_size}:{int(st.st_mtime)}"
        hit = cache["files"].get(key)
        if hit and hit["sig"] == sig:
            keep[key] = hit
            continue
        print(f"[{i}/{len(files)}] reading {key} ({st.st_size / 1e6:.0f} MB)...", flush=True)
        keep[key] = dict(parse_log(path), sig=sig)
    cache["files"] = keep
    with open(CACHE_FILE, "w", encoding="utf-8") as fh:
        json.dump(cache, fh)

    runs = [r for v in keep.values() for r in v["runs"]]
    runs = merge_report_runs(runs, args.index)
    ids = {"s": {}, "n": {}}
    for v in keep.values():
        for name, sid in v.get("spells", {}).items():
            ids["s"].setdefault(name, int(sid))
        for name, nid in v.get("npcs", {}).items():
            ids["n"].setdefault(name, int(nid))
    runs.sort(key=lambda r: r["date"], reverse=True)
    for i, r in enumerate(runs):
        r["id"] = len(runs) - i
    build_html(runs, ids, args.out)
    n = sum(len(r["deaths"]) for r in runs)
    print(f"Done: {len(runs)} runs, {n} deaths -> {args.out}")
    add_link(args.index, os.path.basename(args.out))


def read_report_runs(index_path):
    """Read the run list that mplus_local.py embeds in index.html."""
    try:
        with open(index_path, encoding="utf-8") as fh:
            page = fh.read()
    except OSError:
        return []
    i = page.find("const RUNS =")
    if i < 0:
        return []
    i += len("const RUNS =")
    j = page.find("\n", i)
    try:
        return json.loads(page[i:j].strip().rstrip(";"))
    except ValueError:
        print(f"Note: couldn't read the run list in {index_path}.")
        return []


def merge_report_runs(runs, index_path):
    """Add every run from the main report. Runs whose combat log is gone still
    show who died and what killed them (from mplus_local.py's database), just
    without the 10-second lead-up."""
    report = read_report_runs(index_path)
    if not report:
        return runs

    def when(d):
        return datetime.strptime(d, "%Y-%m-%d %H:%M")

    out = list(runs)
    added = 0
    for rr in report:
        match = None
        for r in runs:
            if r["dungeon"] == rr.get("dungeon") and r["level"] == rr.get("level") and \
                    abs((when(r["date"]) - when(rr["date"])).total_seconds()) <= 120:
                match = r
                break
        if match:
            if rr.get("status"):
                match["status"] = rr["status"]      # Timed / Over time / Abandoned
            continue
        specs = {d["player"]: d.get("spec", "") for d in rr.get("dmg", [])}
        party = sorted([p, specs.get(p, "")] for p in rr.get("players", []))
        out.append({
            "dungeon": rr["dungeon"], "level": rr["level"], "date": rr["date"],
            "status": rr.get("status", ""), "duration": (rr.get("duration") or 0) // 1000,
            "party": party, "bosses": [], "nolog": 1,
            "deaths": [{
                "t": (d.get("t") or 0) // 1000, "who": d.get("player", ""),
                "spec": specs.get(d.get("player"), ""),
                "where": d.get("boss") or "Trash", "boss": 1 if d.get("boss") else 0, "sor": 0,
                "kb": {"ab": d.get("ability") or "Unknown", "src": d.get("killer") or "Unknown",
                       "amt": 0, "ok": 0},
                "dmg": 0, "heal": 0, "hits": [], "kbi": -1, "top": [], "casts": [], "basic": 1,
            } for d in rr.get("deaths", [])],
        })
        added += 1
    if added:
        print(f"Added {added} older runs from {index_path} (no combat log found for them, so killing blows only).")
    return out


LINK_MARK = "<!--death-recap-link-->"     # first version: one button
OLD_NAV_MARKS = ["<!--site-nav-v2-->", "<!--site-nav-v3-->"]   # big colored buttons
LAYOUT_MARK = "<!--site-layout-v4-->"     # current version: top menu + tabs
LAYOUT_END = "<!--site-layout-v4-end-->"

LAYOUT_TOP = LAYOUT_MARK + """<style>
.topnav{margin:0 0 8px;display:flex;gap:16px;font-size:14px}
.topnav a{text-decoration:none;color:#9ecbff}.topnav a.here{color:#fff;font-weight:600}
.tabbar{display:flex;flex-wrap:wrap;gap:6px;margin:18px 0 4px;border-bottom:1px solid #2a3038;padding-bottom:10px}
.tabbar button{background:#262c35;color:#e6e6e6;border:1px solid #333b46;border-radius:999px;padding:6px 14px;font-size:14px;cursor:pointer}
.tabbar button:hover{border-color:#5a6575}.tabbar button.on{background:#c0392b;border-color:#c0392b;color:#fff}
.tabpanel>h2:first-child,.tabpanel>.grid:first-child h2{margin-top:14px}
.morebtn{background:none;border:1px solid #333b46;color:#9ecbff;border-radius:8px;padding:6px 10px;cursor:pointer;font-size:13px}
.filters.compact .field.more:not(:has(select.active)){display:none}
</style><div class="topnav"><a class="here" href="index.html">Mythic+ report</a><a href="deaths.html">Death Recap</a><a href="guides.html">Strategy Guides</a><a href="trends.html">Trends</a></div>
"""

LAYOUT_SCRIPT = """<script>
(function () {
  // Split the long report into tabs. Sections keep their ids, so the report's own code still fills them.
  const wrap = document.querySelector('.wrap'), tiles = document.getElementById('tiles');
  if (!wrap || !tiles) return;
  const TABS = [['overview', 'Overview'], ['deaths', 'Deaths'], ['output', 'Damage & healing'],
                ['taken', 'Damage taken'], ['kicks', 'Interrupts'], ['runs', 'Runs']];
  const RULES = [[/highest keys|boss kills/i, 'overview'], [/who dies|deadliest|deaths per run/i, 'deaths'],
                 [/damage done|healing done|biggest/i, 'output'], [/damage taken|avoidable/i, 'taken'],
                 [/interrupts/i, 'kicks'], [/^runs/i, 'runs']];
  const bar = document.createElement('div'); bar.className = 'tabbar';
  const panels = {};
  TABS.forEach(([id, name]) => {
    const b = document.createElement('button'); b.textContent = name; b.dataset.tab = id;
    b.onclick = () => show(id, true); bar.appendChild(b);
    const p = document.createElement('div'); p.className = 'tabpanel'; p.dataset.tab = id; p.hidden = true; panels[id] = p;
  });
  const rest = []; let seen = false;
  for (const el of [...wrap.children]) { if (seen) rest.push(el); if (el === tiles) seen = true; }
  let cur = null;
  for (const el of rest) {
    if (el.tagName === 'SCRIPT') continue;
    const h = el.matches('h2') ? el : el.querySelector(':scope > div > h2, :scope > h2');
    if (h) { const rule = RULES.find(([re]) => re.test(h.textContent.trim())); if (rule) cur = rule[1]; }
    if (cur) panels[cur].appendChild(el);
  }
  tiles.after(bar);
  let last = bar;
  TABS.forEach(([id]) => { last.after(panels[id]); last = panels[id]; });
  function show(id, remember) {
    if (!panels[id]) id = 'overview';
    TABS.forEach(([t]) => { panels[t].hidden = t !== id; });
    bar.querySelectorAll('button').forEach(b => b.classList.toggle('on', b.dataset.tab === id));
    if (remember) { history.replaceState(null, '', '#' + id); try { localStorage.setItem('mplus_tab', id); } catch (e) {} }
  }
  let start = location.hash.slice(1);
  if (!panels[start]) { try { start = localStorage.getItem('mplus_tab') || 'overview'; } catch (e) { start = 'overview'; } }
  show(start, false);
  // "Click to open that run" jumps to the Runs tab first
  const jump = Element.prototype.scrollIntoView;
  Element.prototype.scrollIntoView = function (...a) {
    const p = this.closest && this.closest('.tabpanel');
    if (p && p.hidden) show(p.dataset.tab, true);
    return jump.apply(this, a);
  };
  // Tuck the less-used filters behind "More filters" (a filter that's in use always stays visible)
  const filters = document.querySelector('.filters'), grid = filters && filters.querySelector('.fgrid');
  if (grid) {
    ['f-status', 'f-best', 'f-min', 'f-max', 'f-victim', 'f-killer'].forEach(id => {
      const f = document.getElementById(id); const lab = f && f.closest('.field'); if (lab) lab.classList.add('more');
    });
    filters.classList.add('compact');
    const box = document.createElement('div'); box.className = 'field'; box.innerHTML = '<span>&nbsp;</span>';
    const btn = document.createElement('button'); btn.className = 'morebtn'; btn.textContent = 'More filters \\u25be';
    btn.onclick = () => { const c = filters.classList.toggle('compact'); btn.textContent = c ? 'More filters \\u25be' : 'Fewer filters \\u25b4'; };
    box.appendChild(btn);
    const reset = document.getElementById('reset'); const rbox = reset && reset.closest('.field');
    rbox ? grid.insertBefore(box, rbox) : grid.appendChild(box);
  }
})();
</script>""" + LAYOUT_END + "\n"


def add_link(index_path, target):
    """Give the main report the shared top menu, tabs and tidier filters
    (mplus_local.py rebuilds it, so this runs every time)."""
    try:
        with open(index_path, encoding="utf-8") as fh:
            page = fh.read()
    except OSError:
        print(f"Note: {index_path} not found, so the menu wasn't added to it.")
        return
    if LAYOUT_MARK in page:
        print(f"{index_path} already has the menu and tabs.")
        return
    if LINK_MARK in page:                      # remove the old single button
        i = page.index(LINK_MARK)
        j = page.find("</a>", i) + len("</a>")
        if page[j:j + 1] == "\n":
            j += 1
        page = page[:i] + page[j:]
    for old in OLD_NAV_MARKS:                  # remove the old big buttons
        if old in page:
            i = page.index(old)
            j = page.find("\n", i)
            page = page[:i] + page[j + 1:]
    page = page.replace("<title>Mythic+ Death Report</title>", "<title>Mythic+ Report</title>", 1)
    page = page.replace("<h1>Mythic+ Death Report</h1>", "<h1>Mythic+ Report</h1>", 1)
    i = page.find("<div class=wrap>")
    if i < 0:
        print(f"Note: couldn't find a spot for the menu in {index_path}.")
        return
    i += len("<div class=wrap>")
    page = page[:i] + "\n" + LAYOUT_TOP + page[i:]
    j = page.rfind("</body>")
    page = (page[:j] + LAYOUT_SCRIPT + page[j:]) if j >= 0 else page + LAYOUT_SCRIPT
    with open(index_path, "w", encoding="utf-8") as fh:
        fh.write(page)
    print(f"Added the top menu and tabs to {index_path}.")


def build_html(runs, ids, out):
    data = json.dumps(runs, separators=(",", ":")).replace("</", "<\\/")
    idjson = json.dumps(ids, separators=(",", ":")).replace("</", "<\\/")
    stamp = datetime.now().strftime("%b %d, %Y %I:%M %p")
    html = TEMPLATE.replace("__IDS__", idjson).replace("__DATA__", data).replace("__STAMP__", stamp)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(html)


TEMPLATE = r"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Death Recap · Most Dishonorable</title>
<style>
body{font-family:Segoe UI,system-ui,sans-serif;background:#111418;color:#e6e6e6;margin:0;padding:24px}
.wrap{max-width:1150px;margin:auto}
a{color:#e67e22}
h1{margin:0 0 4px;font-size:26px}.sub{color:#9aa3ad}
h2{font-size:18px;margin:30px 0 10px;border-bottom:1px solid #2a3038;padding-bottom:6px}
.filters{background:#1b2027;border-radius:12px;padding:14px 16px;margin:18px 0;position:sticky;top:8px;z-index:5;box-shadow:0 4px 16px #0008}
.fgrid{display:flex;flex-wrap:wrap;gap:10px 12px;align-items:flex-end}
.field{display:flex;flex-direction:column;gap:3px;font-size:12px;color:#9aa3ad}
select,input{background:#262c35;color:#e6e6e6;border:1px solid #333b46;border-radius:8px;padding:6px 8px;font-size:13px}
select{min-width:140px;max-width:320px}input[type=search]{width:220px}
select.active,input.active{border-color:#c0392b;background:#2b1f22}
.reset{background:none;border:1px solid #5a6575;color:#cfd6dd;border-radius:8px;padding:6px 12px;cursor:pointer}
.tiles{display:flex;gap:12px;flex-wrap:wrap}
.tile{background:#1b2027;border-radius:10px;padding:14px 18px;min-width:150px}
.tile b{display:block;font-size:22px}.tile span{color:#9aa3ad;font-size:13px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:24px}
@media(max-width:820px){.grid{grid-template-columns:1fr}}
table{width:100%;border-collapse:collapse;font-size:14px}
th{text-align:left;color:#9aa3ad;font-weight:600;padding:6px 8px;border-bottom:1px solid #2a3038}
td{padding:5px 8px;border-bottom:1px solid #1f242b;vertical-align:middle}
td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tr.click{cursor:pointer}tr.click:hover td{background:#1f252d}
.bar{height:8px;background:#c0392b;border-radius:4px;min-width:2px}
.run{background:#161a20;border:1px solid #232933;border-radius:12px;margin:0 0 14px;padding:10px 14px}
.runhead{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:baseline;cursor:pointer}
.runhead b{font-size:16px}.party{color:#9aa3ad;font-size:12px;width:100%}
details{background:#1b2027;border-radius:10px;margin:8px 0;padding:2px 14px}
summary{cursor:pointer;padding:8px 0;line-height:1.5}
summary .tm{display:inline-block;width:48px;color:#9aa3ad;font-variant-numeric:tabular-nums}
.who{font-weight:700}.spec{color:#9aa3ad;font-size:12px}
.kb{color:#ff7b6b}.boss{color:#f1c40f}.trash{color:#9aa3ad}
.ok{color:#2ecc71}.bad{color:#e67e22}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 10px}
.chip{background:#262c35;border-radius:999px;padding:3px 10px;font-size:12px}
.hp{display:inline-block;width:60px;height:6px;background:#2a3038;border-radius:3px;vertical-align:middle;margin-right:6px}
.hp i{display:block;height:6px;border-radius:3px;background:#2ecc71}
.lethal td{background:#2b1f22}
.empty{color:#9aa3ad;padding:8px}
a.wh{color:inherit;text-decoration:underline dotted #5a6575;text-underline-offset:3px}
a.wh:hover{color:#fff;text-decoration-color:#e67e22}
a.wh.kb{color:#ff7b6b}a.wh.boss{color:#f1c40f}
.note{color:#9aa3ad;font-size:12px;margin:4px 0 8px}
</style></head><body><div class=wrap>
<p style="margin:0 0 8px;display:flex;gap:16px;font-size:14px"><a href="index.html" style="text-decoration:none">Mythic+ report</a><a href="deaths.html" style="text-decoration:none;color:#fff;font-weight:600">Death Recap</a><a href="guides.html" style="text-decoration:none">Strategy Guides</a><a href="trends.html" style="text-decoration:none">Trends</a></p>
<h1>Death Recap</h1>
<div class=sub>Who died, what led up to it, and the killing blow · generated __STAMP__</div>

<div class=filters><div class=fgrid>
 <label class=field><span>Run</span><select id=f-run></select></label>
 <label class=field><span>Character</span><select id=f-char></select></label>
 <label class=field><span>Dungeon</span><select id=f-dungeon></select></label>
 <label class=field><span>Where</span><select id=f-where>
   <option value="">Boss + trash</option><option value="boss">Bosses only</option><option value="trash">Trash only</option></select></label>
 <label class=field><span>Search ability or mob</span><input type=search id=f-q placeholder="e.g. Arrow Barrage"></label>
 <div class=field><span>&nbsp;</span><button class=reset id=reset>Reset</button></div>
</div><div class=sub id=f-summary style="font-size:12px;margin-top:8px"></div></div>

<div class=tiles id=tiles></div>
<div id=charbox></div>
<h2>Deaths</h2>
<div class=note>Ability, mob and boss names link to Wowhead (hover for a tooltip). Click a death to see the 10 seconds before it. Hits are oldest to newest; the red row is the killing blow.
 HP is shown when the log records it (spell hits; melee hits don't carry it).</div>
<div id=list></div>
</div>
<script>
const RUNS = __DATA__;
const IDS = __IDS__;   // names -> Wowhead ids, collected from your combat logs
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const k = n => n >= 1e6 ? (n/1e6).toFixed(2).replace(/\.?0+$/,"") + "M" : n >= 1e3 ? Math.round(n/1e3) + "k" : String(n);
const mmss = s => { s = Math.max(0, Math.round(s)); return Math.floor(s/60) + ":" + String(s%60).padStart(2,"0"); };
const dLabel = d => { const x = new Date(d.replace(" ","T")); return x.toLocaleDateString(undefined,{month:"short",day:"numeric"}) + " " + x.toLocaleTimeString(undefined,{hour:"numeric",minute:"2-digit"}); };
// Wowhead links: exact page when the log gave us an id, otherwise a Wowhead search
const NOLINK = new Set(["Melee", "(ground effect)", "Trash", "Unknown", ""]);
function wh(name, kind, cls) {
  const c = cls ? ` ${cls}` : "";
  if (NOLINK.has(name) || String(name).startsWith("Environment")) return cls ? `<span class="${cls}">${esc(name)}</span>` : esc(name);
  const id = kind === "spell" ? IDS.s[name] : IDS.n[name];
  const url = id ? `https://www.wowhead.com/${kind}=${id}` : `https://www.wowhead.com/search?q=${encodeURIComponent(name)}`;
  return `<a class="wh${c}" href="${url}" target="_blank" rel="noopener" title="${id ? "" : "Search Wowhead for "}${esc(name)}">${esc(name)}</a>`;
}
const sp = (n, cls) => wh(n, "spell", cls), np = (n, cls) => wh(n, "npc", cls);
const runLabel = r => `${dLabel(r.date)} · ${r.dungeon} +${r.level}`;

function fill(sel, opts, all) {
  sel.innerHTML = `<option value="">${all}</option>` + opts.map(([v,t]) => `<option value="${esc(v)}">${esc(t)}</option>`).join("");
}
const party = new Set(RUNS.flatMap(r => r.party.map(p => p[0])));
const chars = [...new Set(RUNS.flatMap(r => r.deaths.map(d => d.who).concat(r.party.map(p => p[0]))))].filter(Boolean).sort();
fill($("f-run"), RUNS.map(r => [r.id, runLabel(r) + ` (${r.deaths.length} deaths)`]), "All runs");
fill($("f-char"), chars.map(c => [c, c]), "Everyone");
fill($("f-dungeon"), [...new Set(RUNS.map(r => r.dungeon))].sort().map(d => [d, d]), "All dungeons");

const F = {run:"", char:"", dungeon:"", where:"", q:""};
const ids = {run:"f-run", char:"f-char", dungeon:"f-dungeon", where:"f-where", q:"f-q"};
function readHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  for (const key in F) F[key] = p.get(key) || "";
  for (const key in F) $(ids[key]).value = F[key];
}
function writeHash() {
  const p = new URLSearchParams();
  for (const key in F) if (F[key]) p.set(key, F[key]);
  history.replaceState(null, "", p.toString() ? "#" + p : location.pathname);
}
for (const key in ids) $(ids[key]).addEventListener(key === "q" ? "input" : "change", e => { F[key] = e.target.value; writeHash(); render(); });
$("reset").onclick = () => { for (const key in F) F[key] = ""; for (const key in F) $(ids[key]).value = ""; writeHash(); render(); };
window.addEventListener("hashchange", () => { readHash(); render(); });

function deathMatch(d) {
  if (F.char && d.who !== F.char) return false;
  if (F.where === "boss" && !d.boss) return false;
  if (F.where === "trash" && d.boss) return false;
  if (F.q) {
    const q = F.q.toLowerCase();
    const hay = [d.kb && d.kb.ab, d.kb && d.kb.src, d.where, ...d.hits.flatMap(h => [h[1], h[2]])].join("|").toLowerCase();
    if (!hay.includes(q)) return false;
  }
  return true;
}
function runMatch(r) {
  if (F.run && String(r.id) !== F.run) return false;
  if (F.dungeon && r.dungeon !== F.dungeon) return false;
  if (F.char && !r.party.some(p => p[0] === F.char) && !r.deaths.some(d => d.who === F.char)) return false;
  return true;
}
function setF(key, val) { F[key] = val; $(ids[key]).value = val; writeHash(); render(); }

function deathCard(d, open) {
  const kb = d.kb;
  const kbTxt = kb ? `${sp(kb.ab, "kb")} from ${np(kb.src)}${kb.amt ? ` · ${k(kb.amt)}` : ""}${kb.ok ? ` (${k(kb.ok)} overkill)` : ""}` : `<span class=sub>no damage recorded</span>`;
  if (d.basic) return `<details><summary><span class=tm>${mmss(d.t)}</span>
    <span class=who>${esc(d.who)}</span> <span class=spec>${esc(d.spec)}</span> · ${d.boss ? np(d.where, "boss") : `<span class=trash>Trash</span>`} · ${kbTxt}</summary>
    <div class=note style="padding-bottom:10px">No lead-up for this one: the combat log for this run is no longer on the PC, so only the killing blow was saved.</div></details>`;
  const where = d.boss ? np(d.where, "boss") : `<span class=trash>Trash</span>`;
  const sor = d.sor ? ` <span class=chip title="Holy Priest: time shown is when Spirit of Redemption started">Spirit of Redemption</span>` : "";
  const hits = d.hits.map((h, i) => {
    const last = i === d.kbi;
    const hp = h[5] === "" ? "" : `<span class=hp><i style="width:${h[5]}%;background:${h[5] < 30 ? "#c0392b" : h[5] < 60 ? "#e67e22" : "#2ecc71"}"></i></span>${h[5]}%`;
    return `<tr class="${last ? "lethal" : ""}"><td class=n>${h[0].toFixed(1)}s</td><td>${sp(h[1])}</td><td>${party.has(h[2]) ? esc(h[2]) : np(h[2])}</td><td class=n>${k(h[3])}${h[4] ? ` <span class=kb>(+${k(h[4])})</span>` : ""}</td><td>${hp}</td></tr>`;
  }).join("");
  const top = d.top.map(t => `<tr><td>${sp(t[0])}</td><td class=sub>${t[3].split(", ").map(x => party.has(x) ? esc(x) : np(x)).join(", ")}</td><td class=n>${t[2]}×</td><td class=n>${k(t[1])}</td></tr>`).join("");
  const casts = d.casts.length ? d.casts.map(c => `<span class=chip>${c[0].toFixed(1)}s ${sp(c[1])}</span>`).join("") : `<span class=sub>none in the last 10s</span>`;
  return `<details${open ? " open" : ""}><summary><span class=tm>${mmss(d.t)}</span>
    <span class=who>${esc(d.who)}</span> <span class=spec>${esc(d.spec)}</span> · ${where} · ${kbTxt}${sor}</summary>
    <div class=chips><span class=chip>Damage taken (10s): <b>${k(d.dmg)}</b></span><span class=chip>Healing received (10s): <b>${k(d.heal)}</b></span></div>
    <div class=grid><div><table><tr><th>When</th><th>Ability</th><th>From</th><th class=n>Damage</th><th>HP after</th></tr>${hits || `<tr><td colspan=5 class=empty>No damage in the last 10s</td></tr>`}</table></div>
    <div><table><tr><th>Biggest sources (10s)</th><th>From</th><th class=n>Hits</th><th class=n>Total</th></tr>${top}</table>
    <div class=note style="margin-top:10px">Their own last casts:</div><div class=chips>${casts}</div></div></div>
  </details>`;
}

function render() {
  for (const key in ids) $(ids[key]).classList.toggle("active", !!F[key]);
  const runs = RUNS.filter(runMatch);
  const shown = runs.map(r => ({r, ds: r.deaths.filter(deathMatch)}));
  const all = shown.flatMap(x => x.ds);
  $("f-summary").textContent = `${runs.length} run${runs.length === 1 ? "" : "s"} · ${all.length} death${all.length === 1 ? "" : "s"} shown` + (location.hash ? " · copy the address bar to share this view" : "");

  const count = (arr, f) => { const m = {}; arr.forEach(x => { const v = f(x); if (v) m[v] = (m[v] || 0) + 1; }); return Object.entries(m).sort((a, b) => b[1] - a[1]); };
  const topWho = count(all, d => d.who)[0], topAb = count(all, d => d.kb && d.kb.ab)[0], topSrc = count(all, d => d.kb && !["Environment", "(ground effect)", "Unknown"].includes(d.kb.src) && d.kb.src)[0];
  $("tiles").innerHTML = [
    [all.length, "deaths"], [runs.length ? (all.length / runs.length).toFixed(1) : "0", "deaths per run"],
    [topWho ? `${esc(topWho[0])} (${topWho[1]})` : "—", "died the most"],
    [topAb ? `${esc(topAb[0])} (${topAb[1]})` : "—", "top killing blow"],
    [topSrc ? `${esc(topSrc[0])} (${topSrc[1]})` : "—", "deadliest mob/boss"],
  ].map(([b, s]) => `<div class=tile><b>${b}</b><span>${s}</span></div>`).join("");

  // per-character breakdown
  if (F.char) {
    const mine = all;
    const ab = count(mine, d => d.kb && `${d.kb.ab}|${d.kb.src}`).slice(0, 10);
    const max = ab.length ? ab[0][1] : 1;
    const per = runs.map(r => [r, r.deaths.filter(d => d.who === F.char).length]);
    $("charbox").innerHTML = `<div class=grid><div><h2>What kills ${esc(F.char)}</h2><table><tr><th>Killing blow</th><th>From</th><th class=n>Deaths</th><th></th></tr>` +
      (ab.map(([key, n]) => { const [a, s] = key.split("|"); return `<tr class=click data-q="${esc(a)}"><td>${sp(a)}</td><td class=sub>${np(s)}</td><td class=n>${n}</td><td style="width:30%"><div class=bar style="width:${100 * n / max}%"></div></td></tr>`; }).join("") || `<tr><td colspan=4 class=empty>No deaths 🎉</td></tr>`) +
      `</table></div><div><h2>${esc(F.char)} by run</h2><table><tr><th>Run</th><th class=n>Deaths</th></tr>` +
      per.map(([r, n]) => `<tr class=click data-run="${r.id}"><td>${esc(runLabel(r))}</td><td class=n>${n}</td></tr>`).join("") + `</table></div></div>`;
    $("charbox").querySelectorAll("[data-q]").forEach(el => el.onclick = () => setF("q", el.dataset.q));
    $("charbox").querySelectorAll("[data-run]").forEach(el => el.onclick = () => setF("run", el.dataset.run));
  } else $("charbox").innerHTML = "";

  const openAll = !!F.run && all.length <= 8;
  $("list").innerHTML = shown.filter(x => x.ds.length || (!F.char && !F.q && !F.where)).map(({r, ds}) => {
    const st = r.status === "Abandoned" || !r.status ? `<span class=sub>Abandoned</span>`
      : `<span class=${r.status === "Over time" ? "bad" : "ok"}>${esc(r.status)} ${mmss(r.duration)}</span>`;
    const nolog = r.nolog ? `<span class=chip title="Log file deleted; killing blows only">killing blows only</span>` : "";
    return `<div class=run><div class=runhead data-run="${r.id}" title="Show only this run"><b>${esc(r.dungeon)} +${r.level}</b>
      <span class=sub>${esc(dLabel(r.date))}</span>${st}<span class=sub>${ds.length}${ds.length !== r.deaths.length ? ` of ${r.deaths.length}` : ""} deaths</span>${nolog}
      <span class=party>${r.party.map(p => `<a href="#" data-char="${esc(p[0])}">${esc(p[0])}</a> <span class=spec>${esc(p[1])}</span>`).join(" · ")}</span></div>
      ${ds.map(d => deathCard(d, openAll)).join("") || `<div class=empty>No deaths 🎉</div>`}</div>`;
  }).join("") || `<div class=empty>Nothing matches these filters.</div>`;
  $("list").querySelectorAll(".runhead").forEach(el => el.onclick = e => { if (e.target.dataset.char) return; setF("run", el.dataset.run); });
  $("list").querySelectorAll("[data-char]").forEach(el => el.onclick = e => { e.preventDefault(); setF("char", el.dataset.char); });
}
// clicking a Wowhead link opens it without also changing the filters
document.addEventListener("click", e => { if (e.target.closest("a.wh")) e.stopPropagation(); }, true);
readHash(); render();
</script>
<script>const whTooltips = {colorLinks: false, iconizeLinks: true, renameLinks: false};</script>
<script src="https://wow.zamimg.com/js/tooltips.js"></script></body></html>
"""

if __name__ == "__main__":
    main()
