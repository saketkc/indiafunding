#!/usr/bin/env python3
"""Write feed.xml (RSS 2.0) from the data files: newest calls and opportunities first."""

import datetime, email.utils, json, pathlib, xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE = "https://saket-choudhary.me/indiafunding/"
LIMIT = 150


def items():
    today = datetime.date.today().isoformat()
    for c in json.loads((ROOT / "data" / "scraped.json").read_text())["calls"]:
        op = c.get("opening_date")
        # Forthcoming calls have a future opening_date; publish them in RSS on first_seen instead
        day = (op if op and op <= today else None) or c.get("first_seen")
        if day:
            yield day, "Funding", "", c


def item_xml(day, kind, query, c):
    due = c.get("closing_date")
    suffix = f" (closes {due})" if due else (" (rolling)" if c.get("rolling") else "")
    title = f"[{c['agency_code']}] {c['title']}{suffix}"
    facts = [
        ("Agency", c.get("agency")),
        ("Funder type", c.get("agency_group")),
        ("Type", c.get("scheme_type")),
        ("Area", ", ".join(c.get("areas") or [])),
        ("Funding" if kind == "Funding" else "Offered", c.get("total_funding")),
        ("Duration", c.get("duration")),
        ("Eligibility", c.get("eligibility")),
        ("Format" if kind == "Funding" else "How to respond", c.get("proposal_format")),
        ("Opens", c.get("opening_date")),
        (
            "Closes",
            c.get("closing_date")
            or ("Rolling / open-ended" if c.get("rolling") else None),
        ),
        ("Note", c.get("deadline_note")),
        ("No longer listed since", c.get("delisted")),
        ("Source", c.get("source_label") or "Agency website"),
    ]
    body = "".join(
        f"<p><b>{escape(k)}:</b> {escape(str(v))}</p>" for k, v in facts if v
    )
    when = email.utils.format_datetime(
        datetime.datetime.fromisoformat(day).replace(tzinfo=datetime.timezone.utc)
    )
    # guid includes the deadline: an extension shows up as a new entry
    return (
        f"<item><title>{escape(title)}</title><link>{escape(c.get('url') or SITE + query)}</link>"
        f'<guid isPermaLink="false">{escape(c["id"])}:{due or ("rolling" if c.get("rolling") else "undated")}</guid><pubDate>{when}</pubDate>'
        f"<category>{kind}</category><description>{escape(body)}</description></item>"
    )


def main():
    newest = sorted(items(), key=lambda t: (t[0], t[3]["id"]), reverse=True)[:LIMIT]
    # no lastBuildDate: the file changes only when its entries do, so the daily job commits only then
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel>\n'
        f"<title>Funding calls</title><link>{SITE}</link>\n"
        "<description>New research funding calls from Indian and international funders.</description>\n"
        f'<atom:link href="{SITE}feed.xml" rel="self" type="application/rss+xml"/>\n'
        + "\n".join(item_xml(*t) for t in newest)
        + "\n</channel></rss>\n"
    )
    assert len(ET.fromstring(xml).findall("./channel/item")) == len(
        newest
    )  # well-formed
    (ROOT / "feed.xml").write_text(xml)
    latest = newest[0][0] if newest else "none"
    print(f"feed.xml: {len(newest)} entries, newest {latest}")


if __name__ == "__main__":
    main()
