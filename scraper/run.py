"""Command line runner.

  python -m scraper.run                      # this week's funding news
  python -m scraper.run --input list.txt     # websites, one per line (or a CSV with a domain/website/url column)

Writes output/daily_record_<date>.html and .csv for the companies checked in this run.
"""
from __future__ import annotations

import argparse
import csv
import html
import sys
from datetime import date
from pathlib import Path

from .config import OUTPUT_DIR
from .db import DB
from .pipeline import Pipeline

STATUS = {"fit": "Good fit", "check": "Check yourself", "not_fit": "Not a fit"}
COLUMNS = ["Company", "Website", "Status", "Email", "Contact", "Why", "Checked"]


def read_sites(path: str) -> list[str]:
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig")
    if p.suffix.lower() == ".csv":
        rows = list(csv.DictReader(text.splitlines()))
        if rows:
            col = next((c for c in rows[0] if c and c.strip().lower() in ("domain", "website", "url")), None)
            if col:
                return [r[col].strip() for r in rows if (r.get(col) or "").strip()]
            raise SystemExit("The CSV needs a column called domain, website or url.")
        return []
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def row(l: dict) -> list[str]:
    return [l["name"] or l["domain"], l["website"] or l["domain"], STATUS.get(l["status"], l["status"]), l["email"],
            ", ".join(x for x in [l["contact_name"], l["contact_title"]] if x), l["reason"], l["checked"]]


def write_outputs(leads: list[dict], day: str, out_dir: Path = OUTPUT_DIR) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f"daily_record_{day}.csv"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for l in leads:
            w.writerow(row(l))
    e = html.escape
    body = "".join(
        "<tr>" + "".join(f"<td>{e(str(v or ''))}</td>" for v in row(l)) + "</tr>"
        + (f"<tr class='q'><td colspan='7'>" + "<br>".join(f"“{e(x['quote'])}” — <a href='{e(x['url'])}'>page</a>" for x in l['evidence']) + "</td></tr>" if l["evidence"] else "")
        for l in leads)
    fits = sum(1 for l in leads if l["status"] == "fit")
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Daily record {e(day)}</title><style>
body{{font:15px/1.5 system-ui,sans-serif;background:#f7f7f8;color:#18181b;margin:0;padding:24px}}
main{{max-width:1100px;margin:0 auto}}table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e6e6e9}}
th,td{{text-align:left;padding:10px 12px;border-bottom:1px solid #e6e6e9;vertical-align:top}}th{{color:#6b6b76;font-size:13px}}
tr.q td{{color:#6b6b76;font-size:13px;background:#fbfbfc}}a{{color:#4b3fd1}}</style></head><body><main>
<h1>Daily record — {e(day)}</h1><p>{len(leads)} companies checked, {fits} good fits.</p>
<table><thead><tr>{''.join(f'<th>{c}</th>' for c in COLUMNS)}</tr></thead><tbody>{body}</tbody></table></main></body></html>"""
    html_path = out_dir / f"daily_record_{day}.html"
    html_path.write_text(page, encoding="utf-8")
    return html_path, csv_path


def main(argv=None):
    ap = argparse.ArgumentParser(description="Find SaaS companies that fit Sprinto.")
    ap.add_argument("--input", help="txt (one website per line) or CSV with a domain/website/url column")
    ap.add_argument("--limit", type=int, default=None, help="max companies (default: shortlist_size from the Evidence Map)")
    ap.add_argument("--no-ai", action="store_true", help="use keyword rules even if a Gemini key is set")
    ap.add_argument("--db", default=None, help="SQLite path (default data/leads.db)")
    a = ap.parse_args(argv)

    pipe = Pipeline(DB(a.db))
    limit = a.limit or int(pipe.em.stage1["shortlist_size"])
    sites = read_sites(a.input) if a.input else None
    if a.input and not sites:
        raise SystemExit("No websites found in the input file.")
    print(f"Checking {'websites from ' + a.input if sites else 'this week’s funding news'} "
          f"(Hunter: {'yes' if pipe.keys.hunter else 'no'}, Gemini: {'yes' if pipe.keys.gemini and not a.no_ai else 'no'})")
    run_id = pipe.run(sites=sites, news=not sites, limit=limit, ai=not a.no_ai)
    for r in pipe.snapshot()["results"]:
        print(f"  {r['domain']:<32} {STATUS.get(r['status'], r['status']):<15} {r['email'] or '-':<32} {r['reason']}")
    html_path, csv_path = write_outputs(pipe.db.leads(run_id), date.today().isoformat())
    print(f"Saved {html_path}\n      {csv_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
