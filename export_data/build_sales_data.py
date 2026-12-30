#!/usr/bin/env python3
"""Export Sales data job (public USDA FAS Export Sales Reporting data).

Rebuilds the web JSON for corn, soybeans, wheat, sorghum, soybean meal and soybean oil export SALES from the USDA FAS
ESR API (free key, read only from the FAS_API_KEY environment variable, never written anywhere), checks the
numbers, and writes JSON into data/exports/. Exit codes: 0 = published or nothing to do, 1 = check failed
(nothing written), 2 = could not download a required file.

Week rule is the same as the research bot's export_sales_5yr.py: marketing-year week number = position of the
week ending in the sorted list of that marketing year's week endings. Standard library only.
"""
import argparse, collections, datetime as dt, json, os, re, sys, time
import urllib.error, urllib.request
from fractions import Fraction
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_export_data import Fail, fetch, dump, read_json, num, frac_str, five_stats, sha256_bytes, WASDE_URLS, UA  # noqa: E402

CT = ZoneInfo("America/Chicago")
API = "https://api.fas.usda.gov/api/esr/exports/commodityCode/{c}/allCountries/marketYear/{my}"
API_COUNTRIES = "https://api.fas.usda.gov/api/esr/countries"
ESR_BU = {"corn": 39.3683, "soybeans": 36.7437, "wheat": 36.7437, "sorghum": 39.3683}
COMM = collections.OrderedDict([
    ("corn", dict(code=401, name="Corn", start=9, wasde_to_mt=1e6 / 39.3683, wasde_unit="million bushels")),
    ("soybeans", dict(code=801, name="Soybeans", start=9, wasde_to_mt=1e6 / 36.7437, wasde_unit="million bushels")),
    ("wheat", dict(code=107, name="Wheat", start=6, wasde_to_mt=1e6 / 36.7437, wasde_unit="million bushels")),
    ("sorghum", dict(code=701, name="Sorghum", start=9, wasde_to_mt=1e6 / 39.3683, wasde_unit="million bushels", optional=True)),
    ("soymeal", dict(code=901, name="Soybean meal", start=10, wasde_to_mt=1000 * 0.90718474, wasde_unit="thousand short tons")),
    ("soyoil", dict(code=902, name="Soybean oil", start=10, wasde_to_mt=1e6 / 2204.62262, wasde_unit="million pounds")),
])
WASDE_RANGE = {"corn": (1500, 4500), "soybeans": (1000, 2500), "wheat": (400, 1500), "sorghum": (10, 600),
               "soymeal": (5000, 35000), "soyoil": (100, 6000)}
FALLBACK_NAMES = {"2010": "Mexico", "5700": "China", "5880": "Japan", "5800": "South Korea", "3010": "Colombia"}
NAME_FIX = {"KOREA, REPUBLIC OF": "South Korea", "KOREA, SOUTH": "South Korea", "UNITED KINGDOM": "United Kingdom"}


def log(*a):
    print(*a, flush=True)


def my_end_year(d, start_month):
    return d.year + 1 if d.month >= start_month else d.year


def my_label(end_year):
    return f"{end_year - 1}/{str(end_year)[2:]}"


def expected_thursday(today):
    d = today - dt.timedelta(days=7)
    return d - dt.timedelta(days=(d.weekday() - 3) % 7)


def api_get(url_tmpl, key, local_dir, fname, **fmt):
    if local_dir:
        p = os.path.join(local_dir, fname)
        return json.load(open(p)) if os.path.exists(p) else None
    url = url_tmpl.format(**fmt) + "?api_key=" + key
    for i in range(6):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and i < 5:
                time.sleep(60 * (i + 1))
                continue
            if e.code in (401, 403):
                raise Fail(f"FAS API refused the request (HTTP {e.code}); check the FAS_API_KEY secret", 2)
            if e.code == 404:
                return None
            if i == 5:
                raise Fail(f"FAS API error HTTP {e.code}", 2)
            time.sleep(5 * (i + 1))
        except Exception as e:
            if i == 5:
                raise Fail(f"FAS API request failed: {type(e).__name__}", 2)
            time.sleep(5 * (i + 1))
    return None


def load_my(cid, end_year, key, cache_dir, local_dir, force_fetch):
    c = COMM[cid]
    fname = f"esr_{c['code']}_my{end_year}.json"
    cached = os.path.join(cache_dir, fname) if cache_dir else None
    if not force_fetch and cached and os.path.exists(cached):
        rows = json.load(open(cached))
        have = max((r["weekEndingDate"][:10] for r in rows), default="0000-00-00")
        last_day = dt.date(end_year, c["start"], 1) - dt.timedelta(days=1)
        if have >= (last_day - dt.timedelta(days=7)).isoformat():
            return rows
    rows = api_get(API, key, local_dir, fname, c=c["code"], my=end_year)
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise Fail(f"unexpected FAS API response for {cid} MY{end_year}")
    if cached and rows:
        os.makedirs(cache_dir, exist_ok=True)
        json.dump(rows, open(cached, "w"))
    return rows


def weekly(rows):
    wk = collections.OrderedDict()
    for r in sorted(rows, key=lambda r: r["weekEndingDate"]):
        w = r["weekEndingDate"][:10]
        a = wk.setdefault(w, {"commitments_mt": 0, "accumulated_exports_mt": 0, "outstanding_sales_mt": 0,
                              "weekly_exports_mt": 0, "weekly_net_sales_mt": 0})
        a["commitments_mt"] += r["currentMYTotalCommitment"]
        a["accumulated_exports_mt"] += r["accumulatedExports"]
        a["outstanding_sales_mt"] += r["outstandingSales"]
        a["weekly_exports_mt"] += r["weeklyExports"]
        a["weekly_net_sales_mt"] += r["currentMYNetSales"]
    return wk


def nint(v):
    return int(v) if float(v).is_integer() else v


def country_names(key, local_dir, warnings):
    names = dict(FALLBACK_NAMES)
    try:
        data = api_get(API_COUNTRIES, key, local_dir, "countries.json")
        if isinstance(data, dict):
            for v in data.values():
                if isinstance(v, list):
                    data = v
                    break
        got = 0
        for r in data or []:
            ck = next((k for k in r if re.search(r"countrycode", k, re.I)), None)
            nk = next((k for k in r if re.search(r"countryname|countrydesc", k, re.I)), None) or next(
                (k for k in r if re.search(r"name|desc", k, re.I)), None)
            if ck and nk and r[ck] is not None and r[nk]:
                nm = str(r[nk]).strip()
                names[str(r[ck])] = NAME_FIX.get(nm.upper(), nm.title() if nm.isupper() else nm)
                got += 1
        if not got:
            warnings.append("country names: API list not recognised; using a short fallback table")
    except Fail as e:
        warnings.append(f"country names not loaded: {e}")
    return names


def parse_wasde_all(text):
    out = {}
    heads = {"wheat": r"U\.S\. Wheat Supply and Use", "corn": r"U\.S\. Feed Grains? and Corn Supply and Use",
             "soy": r"U\.S\. Soybeans and Products Supply and Use",
             "sorghum": r"U\.S\. Sorghum, Barley,? and Oats Supply and Use"}
    segs = {}
    for k, pat in heads.items():
        m = re.search(pat, text)
        if m:
            segs[k] = text[m.end():m.end() + 12000]

    def rows_of(seg):
        hdr = None
        for ln in seg.splitlines()[:12]:
            ys = re.findall(r"\d{4}/\d{2}", ln)
            if len(ys) >= 3:
                hdr = ys
                break
        res = []
        for ln in seg.splitlines():
            mm = re.match(r"^\s*Exports\s+((?:[\d,]+(?:\.\d+)?\s+)*[\d,]+(?:\.\d+)?)\s*$", ln)
            if not mm:
                continue
            toks = mm.group(1).split()
            if any("." in t for t in toks) or not hdr or len(toks) != len(hdr):
                continue
            res.append([int(t.replace(",", "")) for t in toks])
        return hdr, res
    if "wheat" in segs:
        h, r = rows_of(segs["wheat"])
        if r:
            out["wheat"] = (h, r[0])
    if "corn" in segs:
        h, r = rows_of(segs["corn"])
        if r:
            out["corn"] = (h, r[0])
    if "sorghum" in segs:
        h, r = rows_of(segs["sorghum"])
        if r:
            out["sorghum"] = (h, r[0])
    if "soy" in segs:
        seg = segs["soy"]
        h, r = rows_of(seg)
        if len(r) >= 3 and seg.find("SOYBEAN OIL") != -1 and seg.find("SOYBEAN OIL") < seg.find("SOYBEAN MEAL"):
            out["soybeans"], out["soyoil"], out["soymeal"] = (h, r[0]), (h, r[1]), (h, r[2])
    return out


def get_wasde(today, labels, local_file, prev_latest, warnings):
    got, rel = {}, None
    try:
        if local_file:
            text, hdrs = open(local_file, encoding="latin-1").read(), {}
        else:
            text, hdrs, d = None, {}, today
            for _ in range(3):
                body, hdrs = fetch(WASDE_URLS[0].format(mm=f"{d.month:02d}", yy=f"{d.year % 100:02d}"), tries=2, allow_404=True)
                if body is not None:
                    text = body.decode("latin-1")
                    break
                d = d.replace(day=1) - dt.timedelta(days=1)
            if text is None:
                raise Fail("WASDE text not found", 2)
        parsed = parse_wasde_all(text)
        for cid, (hdr, vals) in parsed.items():
            if cid not in labels:
                continue
            idx = [i for i, y in enumerate(hdr) if y == labels[cid]]
            if idx:
                v = vals[idx[-1]]
                lo, hi = WASDE_RANGE[cid]
                if lo <= v <= hi:
                    got[cid] = v
                else:
                    warnings.append(f"WASDE {cid}: value {v} outside the expected range {lo}-{hi}, not used")
        m = re.search(r"Approved by the World Agricultural Outlook Board\s+([A-Z][a-z]+ \d{1,2}, \d{4})", text)
        if m:
            rel = dt.datetime.strptime(m.group(1), "%B %d, %Y").date().isoformat()
        elif hdrs.get("Last-Modified"):
            try:
                rel = dt.datetime.strptime(hdrs["Last-Modified"], "%a, %d %b %Y %H:%M:%S GMT").date().isoformat()
            except ValueError:
                pass
    except Fail as e:
        warnings.append(f"WASDE not updated: {e}")
    prev = (prev_latest or {}).get("commodities", {})
    for cid in COMM:
        if cid not in got and not any(cid in w for w in warnings if w.startswith("WASDE")):
            warnings.append(f"WASDE {cid}: no estimate found in the WASDE text")
    res = {}
    for cid in COMM:
        if cid in got:
            res[cid] = (got[cid], rel)
        elif cid in prev and prev[cid].get("wasde_value") is not None:
            res[cid] = (prev[cid]["wasde_value"], prev[cid].get("wasde_release_date"))
            warnings.append(f"WASDE {cid}: kept previous value (not parsed this run)")
    return res


def run(args):
    today = dt.date.fromisoformat(args.today) if args.today else dt.datetime.now(CT).date()
    out_dir = args.out
    os.makedirs(out_dir, exist_ok=True)
    key = os.environ.get("FAS_API_KEY", "")
    if not key and not args.api_dir:
        raise Fail("FAS_API_KEY is not set (add it as a GitHub Actions secret)", 2)
    prev_latest = read_json(os.path.join(out_dir, "sales_latest.json"))
    warnings = []
    exp = expected_thursday(today)
    published = prev_latest["week_ending"] if prev_latest else None

    per = {}
    rowsmy = {}
    for cid, c in COMM.items():
        cur_end = my_end_year(exp, c["start"])
        mys = {}
        try:
            for ey in range(cur_end - 5, cur_end + 1):
                force = (ey >= cur_end - 1) or args.force
                rows = load_my(cid, ey, key, args.cache_dir, args.api_dir, force)
                mys[ey] = weekly(rows)
                rowsmy[(cid, ey)] = rows
        except Fail as e:
            if not c.get("optional") or e.code == 2 and "refused" in str(e):
                raise
            warnings.append(f"{cid}: skipped, could not load ESR data ({e})")
            continue
        if not mys[cur_end]:
            if c.get("optional"):
                warnings.append(f"{cid}: skipped, no ESR data yet for {my_label(cur_end)}")
                continue
            log(f"{cid}: no data yet for {my_label(cur_end)}")
            if args.strict:
                raise Fail(f"strict: no ESR data for {cid} {my_label(cur_end)}")
            return 0
        per[cid] = (cur_end, mys)
    latest_week = min(max(mys[cur_end]) for cid, (cur_end, mys) in per.items() if not COMM[cid].get("optional"))
    for cid in [k for k, (ce, my_) in per.items() if COMM[k].get("optional") and max(my_[ce]) != latest_week]:
        warnings.append(f"{cid}: skipped, latest ESR week {max(per[cid][1][per[cid][0]])} differs from {latest_week}")
        del per[cid]
    log(f"today {today}, latest ESR week {latest_week}, published {published}, expected {exp}")
    if published and latest_week < published:
        raise Fail(f"ESR latest week {latest_week} is older than published {published}")
    if published and latest_week == published and not args.force:
        log("nothing new")
        if args.strict and published < exp.isoformat():
            raise Fail(f"strict: published week {published} is older than expected {exp}")
        return 0
    if latest_week < exp.isoformat() and not args.force:
        log(f"ESR does not have week {exp} yet")
        if args.strict:
            raise Fail(f"strict: ESR still at {latest_week}, expected {exp}")
        return 0

    for cid, (cur_end, mys) in list(per.items()):
        try:
            for ey, wk in mys.items():
                ds = [dt.date.fromisoformat(w) for w in wk]
                if any((b - a).days != 7 for a, b in zip(ds, ds[1:])):
                    raise Fail(f"{cid} {my_label(ey)}: weeks not exactly 7 days apart (missing or duplicated week)")
                for w, v in wk.items():
                    if v["commitments_mt"] != v["accumulated_exports_mt"] + v["outstanding_sales_mt"]:
                        raise Fail(f"{cid} {my_label(ey)} {w}: commitments are not accumulated exports plus outstanding sales")
            old = read_json(os.path.join(out_dir, f"sales_{cid}.json"))
            if old:
                n_new = {my_label(ey): len(wk) for ey, wk in mys.items()}
                for lab, n_old in old.get("weeks_per_marketing_year", {}).items():
                    if lab in n_new and n_new[lab] < n_old:
                        raise Fail(f"{cid} {lab}: week count fell from {n_old} to {n_new[lab]}")
        except Fail as e:
            if not COMM[cid].get("optional"):
                raise
            warnings.append(f"{cid}: skipped, check failed ({e})")
            del per[cid]

    labels = {cid: my_label(per[cid][0]) for cid in per}
    wasde = get_wasde(today, labels, args.wasde_file, prev_latest, warnings)
    names = country_names(key, args.api_dir, warnings)
    now = dt.datetime.now(CT).isoformat(timespec="seconds")
    source = "USDA FAS Export Sales Reporting (ESR), all countries summed per week"
    latest = {"week_ending": latest_week, "release_date": today.isoformat(), "generated_at": now,
              "generated_at_zone": "America/Chicago", "units": "metric tons (MT), exact", "commodities": {}}
    outputs = {}
    for cid, (cur_end, mys) in per.items():
        c = COMM[cid]
        prior = [cur_end - k for k in range(5, 0, -1)]
        last = cur_end - 1
        cols = list(range(cur_end - 5, cur_end + 1))
        lists = {ey: list(mys[ey].items()) for ey in cols}
        max_weeks = max(len(v) for v in lists.values())
        weeks = []
        for i in range(1, max_weeks + 1):
            row = {"week_number": i, "by_marketing_year": {}}
            for ey in cols:
                if i <= len(lists[ey]):
                    w, v = lists[ey][i - 1]
                    row["by_marketing_year"][my_label(ey)] = {"week_ending": w, **{k: nint(x) for k, x in v.items()}}
                else:
                    row["by_marketing_year"][my_label(ey)] = None
            for kind in ("commitments_mt", "accumulated_exports_mt"):
                vals = [lists[ey][i - 1][1][kind] if i <= len(lists[ey]) else None for ey in prior]
                avg, lo, hi, nn = five_stats(vals)
                k = kind[:-3]
                row[f"{k}_5yr_avg_mt"] = num(avg) if avg is not None else None
                row[f"{k}_5yr_avg_mt_exact"] = frac_str(avg) if avg is not None else None
                row[f"{k}_5yr_min_mt"] = lo
                row[f"{k}_5yr_max_mt"] = hi
                row[f"{k}_n_years_in_5yr"] = nn
            weeks.append(row)
        n = len(lists[cur_end])
        obj = {"esr_commodity_code": c["code"], "commodity": cid, "commodity_name": c["name"], "units": "metric tons (MT), exact",
               "source": source, "current_marketing_year": my_label(cur_end),
               "five_year_average_marketing_years": [my_label(e) for e in prior],
               "latest_week_ending": lists[cur_end][-1][0], "latest_week_number": n,
               "weeks_per_marketing_year": {my_label(e): len(lists[e]) for e in cols}, "weeks": weeks}
        outputs[f"sales_{cid}.json"] = obj
        cw, cv = lists[cur_end][-1]
        yw, yv = (lists[last][n - 1] if n <= len(lists[last]) else (None, None))
        wv = wasde.get(cid)
        latest["commodities"][cid] = {
            "commodity_name": c["name"], "marketing_year": my_label(cur_end), "week_number": n, "week_ending": cw,
            **{k: nint(x) for k, x in cv.items()},
            "year_ago_week_ending": yw, "year_ago_commitments_mt": nint(yv["commitments_mt"]) if yv else None,
            "wasde_value": wv[0] if wv else None, "wasde_unit": c["wasde_unit"],
            "wasde_mt": round(wv[0] * c["wasde_to_mt"]) if wv else None,
            "wasde_release_date": wv[1] if wv else None, "wasde_marketing_year": my_label(cur_end),
            "pct_of_wasde": round(cv["commitments_mt"] / (wv[0] * c["wasde_to_mt"]) * 100, 1) if wv else None}

        cmap = {}
        for ey in (cur_end, last):
            rows = rowsmy[(cid, ey)]
            wlist = [w for w, _ in lists[ey]]
            widx = {w: i for i, w in enumerate(wlist)}
            by = {}
            for r in rows:
                code = str(r["countryCode"])
                w = r["weekEndingDate"][:10]
                if w not in widx:
                    continue
                d = by.setdefault(code, {k: [0] * len(wlist) for k in ("c", "a", "o", "n", "x")})
                i = widx[w]
                d["c"][i] += r["currentMYTotalCommitment"]
                d["a"][i] += r["accumulatedExports"]
                d["o"][i] += r["outstandingSales"]
                d["n"][i] += r["currentMYNetSales"]
                d["x"][i] += r["weeklyExports"]
            by = {k: {kk: [nint(x) for x in vv] for kk, vv in v.items()} for k, v in by.items()
                  if any(any(vv) for vv in v.values())}
            for code in by:
                cmap[code] = names.get(code, f"Country {code}")
            tot_c = [sum(d["c"][i] for d in by.values()) for i in range(len(wlist))]
            if tot_c and abs(tot_c[-1] - lists[ey][-1][1]["commitments_mt"]) > 0:
                if c.get("optional"):
                    warnings.append(f"{cid}: skipped, country rows do not add to the all-country total for {my_label(ey)}")
                    outputs.pop(f"sales_{cid}.json", None)
                    latest["commodities"].pop(cid, None)
                    cmap = None
                    break
                raise Fail(f"{cid} {my_label(ey)}: country rows do not add to the all-country total")
            cmap.setdefault("_my", {})[my_label(ey)] = {"weeks": wlist, "by_country": by}
        if cmap is None:
            continue
        outputs[f"sales_countries_{cid}.json"] = {
            "commodity": cid, "commodity_name": c["name"], "units": "metric tons (MT), exact",
            "fields": {"c": "total commitments", "a": "accumulated exports", "o": "outstanding sales",
                       "n": "net sales in the week", "x": "exports in the week"},
            "names": {k: v for k, v in cmap.items() if k != "_my"}, "marketing_years": cmap["_my"]}

    status = {"last_published": now, "week_ending": latest_week, "warnings": warnings,
              "checks": "weeks 7 days apart; commitments = accumulated exports + outstanding sales; country rows add to the total"}
    for name, obj in outputs.items():
        dump(obj, os.path.join(out_dir, name))
    dump(status, os.path.join(out_dir, "sales_status.json"))
    dump(latest, os.path.join(out_dir, "sales_latest.json"))
    log(f"published ESR week ending {latest_week}; warnings: {len(warnings)}")
    for w in warnings:
        log("WARNING:", w)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/exports")
    ap.add_argument("--cache-dir", default=None)
    ap.add_argument("--api-dir", default=None, help="read esr_<code>_my<year>.json from here instead of the API (tests)")
    ap.add_argument("--wasde-file", default=None)
    ap.add_argument("--today", default=None)
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    try:
        sys.exit(run(args))
    except Fail as e:
        print("FAILED:", e, file=sys.stderr)
        sys.exit(e.code)


if __name__ == "__main__":
    main()
