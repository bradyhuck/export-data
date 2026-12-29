#!/usr/bin/env python3
"""Export Explorer data job (public USDA data only, no keys).

Rebuilds the web JSON for corn, soybeans and wheat export INSPECTIONS from the public FGIS yearly
Export Grain Inspection files, checks the result against the AMS WA_GR101 report, and writes JSON
into data/exports/. Exit codes: 0 = published or nothing to do, 1 = check failed (nothing written),
2 = could not download a required file.

Week and marketing-year rules are the same as the research bot's build_inspections_history.py.
Standard library only.
"""
import argparse, csv, datetime as dt, hashlib, io, json, os, re, sys, time
import urllib.error, urllib.request
from collections import defaultdict
from fractions import Fraction
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
FGIS_URL = os.environ.get("FGIS_BASE_URL", "https://fgisonline.ams.usda.gov/ExportGrainReport") + "/CY{year}.csv"
WA_URL = "https://www.ams.usda.gov/mnreports/wa_gr101.txt"
WASDE_URLS = ["https://www.usda.gov/oce/commodity/wasde/wasde{mm}{yy}.txt"]
UA = {"User-Agent": "EmpowerAgExportExplorer/1.0 (public USDA data; contact empoweragtrading.com)"}

COMMODITIES = {
    "corn": {"grain": "CORN", "name": "Corn", "wasde_range": (1500, 4500)},
    "soybeans": {"grain": "SOYBEANS", "name": "Soybeans", "wasde_range": (1000, 2500)},
    "wheat": {"grain": "WHEAT", "name": "Wheat", "wasde_range": (400, 1500)},
}
WHEAT_CLASS_CODES = {
    "HRS": "Hard Red Spring", "HRW": "Hard Red Winter", "SRW": "Soft Red Winter",
    "SWW": "Soft White", "DUWH": "Durum", "XWHT": "Mixed",
    "HDWH": "FGIS code HDWH (not confirmed against a WA_GR101 column)",
    "UNCL": "FGIS code UNCL (not confirmed against a WA_GR101 column)",
}
MAX_CURRENT_MY_WEEK_CHANGE = 0.25


class Fail(Exception):
    def __init__(self, msg, code=1):
        super().__init__(msg)
        self.code = code


def log(*a):
    print(*a, flush=True)


def my_label(code):
    return f"20{code[:2]}/{code[2:]}"


def my_code(start_year):
    return f"{start_year % 100:02d}{(start_year + 1) % 100:02d}"


def num(v):
    if isinstance(v, Fraction):
        return int(v) if v.denominator == 1 else float(v)
    return v


def frac_str(v):
    return str(v.numerator) if v.denominator == 1 else f"{v.numerator}/{v.denominator}"


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------- download
def fetch(url, tries=4, allow_404=False):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=180) as r:
                return r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            if e.code == 404 and allow_404:
                return None, {}
            last = e
        except Exception as e:
            last = e
        time.sleep(5 * (i + 1))
    raise Fail(f"download failed: {url}: {last}", 2)


def get_fgis_files(today, cache_dir, local_dir):
    cy_now = today.year
    first_year = cy_now - 7 if today.month < 9 else cy_now - 6
    years = list(range(first_year, cy_now + 1))
    files = {}
    for y in years:
        if local_dir:
            p = os.path.join(local_dir, f"CY{y}.csv")
            if os.path.exists(p):
                files[y] = open(p, "rb").read()
            elif y == cy_now:
                log(f"CY{y}.csv not in local dir; continuing without it")
            else:
                raise Fail(f"missing local file {p}", 2)
            continue
        cached = os.path.join(cache_dir, f"CY{y}.csv") if cache_dir else None
        if cached and y < cy_now - 1 and os.path.exists(cached):
            files[y] = open(cached, "rb").read()
            continue
        body, _ = fetch(FGIS_URL.format(year=y), allow_404=(y == cy_now))
        if body is None:
            log(f"CY{y}.csv not posted yet (HTTP 404); continuing with earlier years")
            continue
        files[y] = body
        if cached:
            os.makedirs(cache_dir, exist_ok=True)
            open(cached, "wb").write(body)
    if not files:
        raise Fail("no FGIS files available", 2)
    return files


def load_rows(files):
    rows = []
    for y in sorted(files):
        text = files[y].decode("latin-1")
        for x in csv.DictReader(io.StringIO(text, newline="")):
            g = x["Grain"].strip()
            if g in ("CORN", "SOYBEANS", "WHEAT"):
                mt = x["Metric Ton"].strip()
                rows.append(dict(grain=g, thursday=x["Thursday"].strip(), my=x["MKT YR"].strip(),
                                 mt=int(float(mt)) if mt else 0, dest=x["Destination"].strip(),
                                 cls=x["Class"].strip()))
    return rows


# ---------------------------------------------------------------- weeks
def build_weeks(rows):
    all_weeks = sorted({r["thursday"] for r in rows})
    weekly = defaultdict(int)
    for r in rows:
        weekly[(r["grain"], r["my"], r["thursday"])] += r["mt"]
    out = {}
    for cid, c in COMMODITIES.items():
        g = c["grain"]
        mys = sorted({my for (gg, my, th) in weekly if gg == g})
        per_my = {}
        for my in mys:
            ths = sorted(th for (gg, m, th) in weekly if gg == g and m == my)
            span = [t for t in all_weeks if ths[0] <= t <= ths[-1]]
            cum = 0
            recs = []
            for i, t in enumerate(span, 1):
                mt = weekly.get((g, my, t), 0)
                cum += mt
                recs.append({"week_number": i, "thursday": t,
                             "week_ending": dt.datetime.strptime(t, "%Y%m%d").date().isoformat(),
                             "weekly_mt": mt, "cumulative_mt": cum, "reported": t in ths})
            per_my[my] = recs
        first_week = all_weeks[0]
        out[cid] = {my: recs for my, recs in per_my.items() if recs[0]["thursday"] != first_week}
    return out


def five_stats(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None, None, None, 0
    return Fraction(sum(vals), len(vals)), min(vals), max(vals), len(vals)


def my_context(per_my):
    cur = max(per_my)
    cur_start = 2000 + int(cur[:2])
    prior = [my_code(y) for y in range(cur_start - 5, cur_start)]
    last = my_code(cur_start - 1)
    return cur, cur_start, prior, last


def build_inspections_obj(cid, per_my, source):
    cur, cur_start, prior, last = my_context(per_my)
    cols = [my_code(y) for y in range(cur_start - 6, cur_start + 1) if my_code(y) in per_my]
    max_weeks = max(len(per_my[m]) for m in cols)
    n_cur = len(per_my[cur])
    cur_last = dt.date.fromisoformat(per_my[cur][-1]["week_ending"])
    weeks = []
    for i in range(1, max_weeks + 1):
        if i <= n_cur:
            cdate = per_my[cur][i - 1]["week_ending"]
        else:
            cdate = (cur_last + dt.timedelta(days=7 * (i - n_cur))).isoformat()
        row = {"week_number": i, "current_my_week_ending": cdate, "by_marketing_year": {}}
        for m in cols:
            recs = per_my[m]
            if i <= len(recs):
                row["by_marketing_year"][my_label(m)] = {
                    "week_ending": recs[i - 1]["week_ending"], "weekly_mt": recs[i - 1]["weekly_mt"],
                    "cumulative_mt": recs[i - 1]["cumulative_mt"]}
            else:
                row["by_marketing_year"][my_label(m)] = None
        for kind in ("weekly_mt", "cumulative_mt"):
            vals = [per_my[m][i - 1][kind] if (m in per_my and i <= len(per_my[m])) else None for m in prior]
            avg, lo, hi, n = five_stats(vals)
            key = "weekly" if kind == "weekly_mt" else "cumulative"
            row[f"{key}_5yr_avg_mt"] = num(avg) if avg is not None else None
            row[f"{key}_5yr_avg_mt_exact"] = frac_str(avg) if avg is not None else None
            row[f"{key}_5yr_min_mt"] = lo
            row[f"{key}_5yr_max_mt"] = hi
            row[f"{key}_n_years_in_5yr"] = n
        weeks.append(row)
    return {
        "commodity": cid, "commodity_name": COMMODITIES[cid]["name"], "units": "metric tons (MT), exact",
        "source": source, "current_marketing_year": my_label(cur), "last_marketing_year": my_label(last),
        "five_year_average_marketing_years": [my_label(m) for m in prior],
        "latest_week_ending": per_my[cur][-1]["week_ending"], "latest_week_number": n_cur,
        "method": ("Marketing-year week 1 is the Thursday week containing the MY start (Sep 1 corn and soybeans, "
                   "Jun 1 wheat); lots in the straddling week are assigned by certificate MKT YR. 5-yr avg/min/max use "
                   "the prior 5 completed MYs that have that week number; *_n_years_in_5yr gives the count and "
                   "*_5yr_avg_mt_exact the unrounded fraction."),
        "weeks": weeks,
    }


def build_destinations_obj(cid, per_my, rows, source):
    g = COMMODITIES[cid]["grain"]
    cur, cur_start, prior, last = my_context(per_my)
    years = [my_code(cur_start - 6)] + prior + [cur]
    years = [m for m in years if m in per_my]
    wk_index = {(my, r["thursday"]): r["week_number"] for my, recs in per_my.items() for r in recs}
    agg = defaultdict(int)
    cls_agg = defaultdict(int)
    for r in rows:
        if r["grain"] != g or r["my"] not in per_my:
            continue
        k = wk_index.get((r["my"], r["thursday"]))
        if k is None:
            continue
        agg[(r["my"], k, r["dest"])] += r["mt"]
        if g == "WHEAT":
            cls_agg[(r["my"], k, r["cls"])] += r["mt"]
    series = {}
    for m in years:
        dests = sorted({d for (mm, k, d) in agg if mm == m})
        wk_list = []
        for r in per_my[m]:
            dd = {d: agg[(m, r["week_number"], d)] for d in dests if agg.get((m, r["week_number"], d))}
            if sum(dd.values()) != r["weekly_mt"]:
                raise Fail(f"destination sum mismatch {cid} {m} week {r['week_number']}")
            wk_list.append({"week_number": r["week_number"], "week_ending": r["week_ending"],
                            "weekly_total_mt": r["weekly_mt"], "destinations_mt": dd})
        series[my_label(m)] = {"destinations": dests, "weeks": wk_list}
    n_cur = len(per_my[cur])

    def mytd_by_dest(m, n):
        t = defaultdict(int)
        for (mm, k, d), v in agg.items():
            if mm == m and k <= n:
                t[d] += v
        return t

    def top_table(m, n):
        t = mytd_by_dest(m, n)
        tot = sum(t.values())
        ranked = sorted(t.items(), key=lambda kv: (-kv[1], kv[0]))
        top = [{"rank": i + 1, "destination_fgis": d, "mt": v,
                "share_pct": round(v / tot * 100, 4) if tot else None} for i, (d, v) in enumerate(ranked[:15])]
        unk = sum(v for d, v in t.items() if d in ("UNKNOWN", "OTHER") or "UNKNOWN" in d)
        return {"marketing_year": my_label(m), "through_week_number": n,
                "through_week_ending": per_my[m][n - 1]["week_ending"], "total_mt": tot,
                "top15": top, "top15_share_pct": round(sum(x["mt"] for x in top) / tot * 100, 4) if tot else None,
                "unknown_or_other_mt": unk,
                "unknown_or_other_share_pct": round(unk / tot * 100, 4) if tot else None,
                "destination_count": len(t)}

    obj = {
        "commodity": cid, "commodity_name": COMMODITIES[cid]["name"], "units": "metric tons (MT), exact",
        "source": source,
        "destination_names": "FGIS abbreviations as stored; no spelling variants of the same destination were found, so no names were merged",
        "eu_grouping": "Not grouped; EU member states are listed separately as FGIS reports them",
        "current_marketing_year": my_label(cur),
        "five_year_average_marketing_years": [my_label(m) for m in prior],
        "series_by_marketing_year": series,
        "mytd_top15_current": top_table(cur, n_cur),
        "mytd_top15_last_year_same_week": top_table(last, n_cur),
    }
    if g == "WHEAT":
        classes = sorted({c for (mm, k, c) in cls_agg})
        cs = {}
        for m in years:
            cs[my_label(m)] = [{"week_number": r["week_number"], "week_ending": r["week_ending"],
                                "classes_mt": {c: cls_agg[(m, r["week_number"], c)] for c in classes
                                               if cls_agg.get((m, r["week_number"], c))}}
                               for r in per_my[m]]

        def cls_mytd(m, n):
            t = defaultdict(int)
            for (mm, k, c), v in cls_agg.items():
                if mm == m and k <= n:
                    t[c] += v
            tot = sum(t.values())
            return {"marketing_year": my_label(m), "through_week_number": n, "total_mt": tot,
                    "classes": [{"class_fgis": c, "mt": v, "share_pct": round(v / tot * 100, 4)}
                                for c, v in sorted(t.items(), key=lambda kv: -kv[1])]}
        obj["wheat_class_codes"] = WHEAT_CLASS_CODES
        obj["wheat_class_weekly_by_marketing_year"] = cs
        obj["wheat_class_mytd_current"] = cls_mytd(cur, n_cur)
        obj["wheat_class_mytd_last_year_same_week"] = cls_mytd(last, n_cur)
        lw = per_my[cur][-1]
        obj["wheat_class_latest_week"] = {
            "week_ending": lw["week_ending"],
            "classes_mt": {c: cls_agg[(cur, lw["week_number"], c)] for c in classes
                           if cls_agg.get((cur, lw["week_number"], c))}}
    return obj


# ---------------------------------------------------------------- WA_GR101 check
def comma(n):
    return f"{int(n):,}"


def wa_has(text, vals):
    return all(comma(v) in text for v in vals)


def reconcile(per, prev_latest, wa_text):
    """Return ('ok', rows) when the latest weekly and MYTD totals for all three grains appear in the AMS report text,
    ('not_ready', rows) when the report still shows the previously published week, or raise Fail."""
    rows, ok_all = [], True
    for cid, per_my in per.items():
        cur = max(per_my)
        rec = per_my[cur][-1]
        found = wa_has(wa_text, [rec["weekly_mt"], rec["cumulative_mt"]])
        rows.append({"commodity": cid, "week_ending": rec["week_ending"], "weekly_mt": rec["weekly_mt"],
                     "mytd_mt": rec["cumulative_mt"], "found_in_wa_gr101": found})
        ok_all = ok_all and found
    if ok_all:
        return "ok", rows
    if prev_latest:
        pc = prev_latest.get("commodities", {})
        still_old = all(
            wa_has(wa_text, [c["weekly_mt"], c["mytd_mt"]]) for c in pc.values()) if pc else False
        if still_old:
            return "not_ready", rows
    raise Fail("FGIS totals do not match WA_GR101: " + json.dumps(rows))


# ---------------------------------------------------------------- WASDE
def parse_wasde(text, cur_my_by_cid):
    """Return {cid: mbu} read from the 'Exports' rows of the U.S. supply and use tables, column chosen by marketing year."""
    heads = {
        "wheat": r"U\.S\. Wheat Supply and Use",
        "corn": r"U\.S\. Feed Grains? and Corn Supply and Use",
        "soybeans": r"U\.S\. Soybeans and Products Supply and Use",
    }
    out = {}
    for cid, pat in heads.items():
        m = re.search(pat, text)
        if not m:
            continue
        seg = text[m.end():m.end() + 9000]
        hdr = None
        for ln in seg.splitlines()[:12]:
            ys = re.findall(r"\d{4}/\d{2}", ln)
            if len(ys) >= 3:
                hdr = ys
                break
        if not hdr:
            continue
        want = cur_my_by_cid[cid].replace("20", "20", 1)
        for ln in seg.splitlines():
            mm = re.match(r"^\s*Exports\s+((?:[\d,]+(?:\.\d+)?\s+)*[\d,]+(?:\.\d+)?)\s*$", ln)
            if not mm:
                continue
            toks = mm.group(1).split()
            if any("." in t for t in toks):
                continue
            vals = [int(t.replace(",", "")) for t in toks]
            if len(vals) != len(hdr):
                continue
            idx = [i for i, y in enumerate(hdr) if y == want]
            if not idx:
                break
            v = vals[idx[-1]]
            lo, hi = COMMODITIES[cid]["wasde_range"]
            if lo <= v <= hi:
                out[cid] = v
            break
    return out


def wasde_release_date(text, headers):
    m = re.search(r"Approved by the World Agricultural Outlook Board\s+([A-Z][a-z]+ \d{1,2}, \d{4})", text)
    if m:
        try:
            return dt.datetime.strptime(m.group(1), "%B %d, %Y").date().isoformat()
        except ValueError:
            pass
    lm = (headers or {}).get("Last-Modified")
    if lm:
        try:
            return dt.datetime.strptime(lm, "%a, %d %b %Y %H:%M:%S GMT").date().isoformat()
        except ValueError:
            pass
    return None


def get_wasde(today, cur_my_by_cid, local_file, prev_latest, warnings):
    got, rel, src = {}, None, None
    try:
        if local_file:
            text, hdrs = open(local_file, encoding="latin-1").read(), {}
        else:
            text, hdrs = None, {}
            d = today
            for _ in range(3):
                url = WASDE_URLS[0].format(mm=f"{d.month:02d}", yy=f"{d.year % 100:02d}")
                body, hdrs = fetch(url, tries=2, allow_404=True)
                if body is not None:
                    text, src = body.decode("latin-1"), url
                    break
                d = (d.replace(day=1) - dt.timedelta(days=1))
            if text is None:
                raise Fail("WASDE text not found", 2)
        got = parse_wasde(text, cur_my_by_cid)
        rel = wasde_release_date(text, hdrs)
    except Fail as e:
        warnings.append(f"WASDE not updated: {e}")
    prev = (prev_latest or {}).get("commodities", {})
    result, stale = {}, False
    for cid in COMMODITIES:
        if cid in got:
            result[cid] = {"mbu": got[cid], "release": rel, "stale": False}
        elif cid in prev and prev[cid].get("wasde_export_estimate_mbu") is not None:
            result[cid] = {"mbu": prev[cid]["wasde_export_estimate_mbu"],
                           "release": prev[cid].get("wasde_release_date"), "stale": True}
            warnings.append(f"WASDE {cid}: kept previous value (not parsed this run)")
    return result


# ---------------------------------------------------------------- output
def dump(obj, path):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, separators=(",", ":"), ensure_ascii=True)
        fh.write("\n")
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def read_first_published(path):
    out = {}
    if os.path.exists(path):
        with open(path, newline="") as fh:
            for r in csv.DictReader(fh):
                out[(r["commodity"], r["marketing_year"], r["week_ending"])] = r
    return out


def expected_thursday(today):
    d = today - dt.timedelta(days=4)
    return d - dt.timedelta(days=(d.weekday() - 3) % 7)


def guard_earlier_weeks(per, out_dir, warnings):
    changes = []
    for cid, per_my in per.items():
        for my, recs in per_my.items():
            nums = [r["week_number"] for r in recs]
            if nums != list(range(1, len(recs) + 1)):
                raise Fail(f"{cid} {my}: week numbers not contiguous")
            ds = [dt.date.fromisoformat(r["week_ending"]) for r in recs]
            if any((b - a).days != 7 for a, b in zip(ds, ds[1:])):
                raise Fail(f"{cid} {my}: weeks not exactly 7 days apart (missing or duplicated week)")
        old = read_json(os.path.join(out_dir, f"inspections_{cid}.json"))
        if not old:
            continue
        cur, cur_start, _, _ = my_context(per_my)
        window = {my_label(my_code(y)) for y in range(cur_start - 6, cur_start + 1)}
        newidx = {(my_label(my), r["week_number"]): r for my, recs in per_my.items() for r in recs}
        for row in old["weeks"]:
            for lab, v in row["by_marketing_year"].items():
                if not v or lab not in window:
                    continue
                key = (lab, row["week_number"])
                n = newidx.get(key)
                if n is None:
                    raise Fail(f"{cid} {lab} week {row['week_number']} disappeared from the data")
                if n["weekly_mt"] != v["weekly_mt"]:
                    d = n["weekly_mt"] - v["weekly_mt"]
                    pct = d / v["weekly_mt"] if v["weekly_mt"] else None
                    changes.append({"commodity": cid, "marketing_year": lab, "week_ending": v["week_ending"],
                                    "before_mt": v["weekly_mt"], "after_mt": n["weekly_mt"], "diff_mt": d})
                    if lab == my_label(cur) and pct is not None and abs(pct) > MAX_CURRENT_MY_WEEK_CHANGE:
                        raise Fail(f"{cid} {lab} {v['week_ending']} changed by {pct:+.1%} between runs")
                    if lab != my_label(cur):
                        warnings.append(f"{cid} {lab} {v['week_ending']} changed {d:+,d} MT (earlier marketing year)")
    return changes


def run(args):
    today = dt.date.fromisoformat(args.today) if args.today else dt.datetime.now(CT).date()
    out_dir = args.out
    os.makedirs(out_dir, exist_ok=True)
    prev_latest = read_json(os.path.join(out_dir, "latest.json"))
    warnings = []

    files = get_fgis_files(today, args.cache_dir, args.fgis_dir)
    rows = load_rows(files)
    per = build_weeks(rows)
    for cid in COMMODITIES:
        if cid not in per or not per[cid]:
            raise Fail(f"no data built for {cid}")
    latest_thu = max(per[c][max(per[c])][-1]["week_ending"] for c in per)
    published = prev_latest["week_ending"] if prev_latest else None
    exp = expected_thursday(today).isoformat()
    log(f"today {today}, latest FGIS week {latest_thu}, published {published}, expected {exp}")

    if published and latest_thu < published:
        raise Fail(f"FGIS latest week {latest_thu} is older than published {published}")
    if published and latest_thu == published and not args.force:
        log("nothing new")
        if args.strict and published < exp:
            raise Fail(f"strict: published week {published} is older than expected {exp}")
        return 0
    if latest_thu < exp and not args.force:
        log(f"FGIS file does not have week {exp} yet")
        if args.strict:
            raise Fail(f"strict: FGIS still at {latest_thu}, expected {exp}")
        return 0

    if args.skip_reconcile:
        recon_state, recon_rows = "skipped", []
    else:
        if args.wa_file:
            wa_text = open(args.wa_file, encoding="latin-1").read()
        else:
            body, _ = fetch(WA_URL)
            wa_text = body.decode("latin-1")
        recon_state, recon_rows = reconcile(per, prev_latest, wa_text)
        if recon_state == "not_ready":
            log("WA_GR101 still shows the previous week; try again later")
            if args.strict:
                raise Fail("strict: WA_GR101 still shows the previous week")
            return 0

    changes = guard_earlier_weeks(per, out_dir, warnings)

    ys = sorted(files)
    source = f"USDA AMS FGIS yearly Export Grain Inspection files (CY{ys[0]}-CY{ys[-1]}); weekly totals checked against USDA AMS WA_GR101"
    cur_my = {cid: my_label(max(per[cid])) for cid in per}
    wasde = get_wasde(today, cur_my, args.wasde_file, prev_latest, warnings)
    now = dt.datetime.now(CT).isoformat(timespec="seconds")

    fp_path = os.path.join(out_dir, "first_published.csv")
    fp = read_first_published(fp_path)
    new_fp = []
    for cid, per_my in per.items():
        cur = max(per_my)
        rec = per_my[cur][-1]
        key = (cid, my_label(cur), rec["week_ending"])
        if key not in fp:
            new_fp.append({"commodity": cid, "marketing_year": my_label(cur), "week_number": rec["week_number"],
                           "week_ending": rec["week_ending"], "first_published_mt": rec["weekly_mt"],
                           "recorded_on": today.isoformat(), "source": "FGIS file, checked against WA_GR101"})
    insp = {cid: build_inspections_obj(cid, per[cid], source) for cid in per}
    dest = {cid: build_destinations_obj(cid, per[cid], rows, source) for cid in per}

    latest = {"week_ending": latest_thu, "release_date": today.isoformat(),
              "generated_at": now, "generated_at_zone": "America/Chicago",
              "units": {"mt": "metric tons, exact", "wasde": "million bushels"},
              "sources": {"inspections": source,
                          "wasde": "USDA WASDE (usda.gov/oce/commodity/wasde)"},
              "commodities": {}}
    fp_all = dict(fp)
    for r in new_fp:
        fp_all[(r["commodity"], r["marketing_year"], r["week_ending"])] = r
    revisions = []
    for cid, per_my in per.items():
        cur, cur_start, prior, last = my_context(per_my)
        recs = per_my[cur]
        n = len(recs)
        five_cum = [per_my[m][n - 1]["cumulative_mt"] for m in prior]
        avg = Fraction(sum(five_cum), len(five_cum))
        g = COMMODITIES[cid]["grain"]
        dd = defaultdict(int)
        for r in rows:
            if r["grain"] == g and r["my"] == cur and r["thursday"] == recs[-1]["thursday"]:
                dd[r["dest"]] += r["mt"]
        ranked = sorted(dd.items(), key=lambda kv: (-kv[1], kv[0]))
        w = wasde.get(cid)
        latest["commodities"][cid] = {
            "commodity_name": COMMODITIES[cid]["name"], "marketing_year": my_label(cur), "week_number": n,
            "weekly_mt": recs[-1]["weekly_mt"], "prior_week_ending": recs[-2]["week_ending"],
            "prior_week_revised_mt": recs[-2]["weekly_mt"],
            "year_ago_week_ending": per_my[last][n - 1]["week_ending"],
            "year_ago_week_mt": per_my[last][n - 1]["weekly_mt"], "mytd_mt": recs[-1]["cumulative_mt"],
            "last_year_mytd_same_week_mt": per_my[last][n - 1]["cumulative_mt"],
            "five_year_avg_mytd_same_week_mt": num(avg),
            "five_year_avg_mytd_same_week_mt_exact": frac_str(avg),
            "five_year_marketing_years": [my_label(m) for m in prior],
            "wasde_export_estimate_mbu": w["mbu"] if w else None,
            "wasde_marketing_year": my_label(cur),
            "wasde_release_date": w["release"] if w else None,
            "week_total_from_destinations_mt": sum(dd.values()),
            "destinations_latest_week": [{"rank": i + 1, "destination_fgis": d, "mt": v} for i, (d, v) in enumerate(ranked)],
            "top_destinations": [{"rank": i + 1, "destination_fgis": d, "mt": v} for i, (d, v) in enumerate(ranked[:5])],
        }
        for r in recs[-9:]:
            k = (cid, my_label(cur), r["week_ending"])
            if k in fp_all:
                first = int(fp_all[k]["first_published_mt"])
                revisions.append({"commodity": cid, "week_ending": r["week_ending"], "first_published_mt": first,
                                  "current_mt": r["weekly_mt"], "diff_mt": r["weekly_mt"] - first,
                                  "diff_pct": round((r["weekly_mt"] - first) / first * 100, 2) if first else None,
                                  "source": fp_all[k].get("source", "")})
    latest["revisions"] = revisions

    status = {"last_published": now, "week_ending": latest_thu, "reconciliation": recon_state,
              "reconciliation_rows": recon_rows, "warnings": warnings, "earlier_week_changes": changes,
              "fgis_files": {f"CY{y}.csv": {"bytes": len(files[y]), "sha256": sha256_bytes(files[y])} for y in ys}}

    for cid in per:
        dump(insp[cid], os.path.join(out_dir, f"inspections_{cid}.json"))
        dump(dest[cid], os.path.join(out_dir, f"destinations_{cid}.json"))
    if new_fp or not os.path.exists(fp_path):
        write_hdr = not os.path.exists(fp_path)
        with open(fp_path, "a", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=["commodity", "marketing_year", "week_number", "week_ending",
                                                "first_published_mt", "recorded_on", "source"])
            if write_hdr:
                wr.writeheader()
            for r in new_fp:
                wr.writerow(r)
    dump(latest, os.path.join(out_dir, "latest.json"))
    dump(status, os.path.join(out_dir, "status.json"))
    log(f"published week ending {latest_thu}; warnings: {len(warnings)}")
    for w in warnings:
        log("WARNING:", w)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/exports")
    ap.add_argument("--cache-dir", default=None)
    ap.add_argument("--fgis-dir", default=None, help="use local CY<year>.csv files instead of downloading (tests)")
    ap.add_argument("--wa-file", default=None)
    ap.add_argument("--wasde-file", default=None)
    ap.add_argument("--today", default=None)
    ap.add_argument("--strict", action="store_true", help="fail when the expected week is not available")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-reconcile", action="store_true")
    args = ap.parse_args()
    try:
        sys.exit(run(args))
    except Fail as e:
        print("FAILED:", e, file=sys.stderr)
        sys.exit(e.code)


if __name__ == "__main__":
    main()
