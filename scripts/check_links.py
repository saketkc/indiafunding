#!/usr/bin/env python3
"""Report links in the data files that do not answer 200. Exit 1 on a broken one.

check_links.py [--active]   only calls whose deadline has not passed
"""

import concurrent.futures, datetime, json, pathlib, re, ssl, sys, urllib.error, urllib.parse, urllib.request

from scrape import SOFT_404_TITLE, UA, _is_legacy_tls_host, _legacy_ssl_context

DATA = pathlib.Path(__file__).resolve().parent.parent / "data"
INSECURE = _legacy_ssl_context()
INCOMPLETE_CHAIN_HOSTS = {
    "www.grants.gov"
}  # link-check only; incomplete AIA intermediate on macOS OpenSSL
LOGIN_FORM_HOSTS = {"forms.gle", "docs.google.com", "drive.google.com"}


def _allow_insecure_link_check(url):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return _is_legacy_tls_host(url) or host in INCOMPLETE_CHAIN_HOSTS


def status(url, context=None):
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Accept": "text/html,application/pdf,*/*"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30, context=context) as r:
            final_u = r.geturl()
            raw = r.read(32000)
            if "/404" in urllib.parse.urlsplit(final_u).path:
                return "SOFT404"
            if url.lower().endswith(".pdf") and not raw.startswith(b"%PDF"):
                return "BADPDF"
            if not url.lower().endswith(".pdf"):
                b = raw.decode("utf-8", "replace")
                if SOFT_404_TITLE.search(b):
                    return "SOFT404"
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        cause = getattr(e, "reason", e)
        if (
            isinstance(cause, ssl.SSLError)
            and context is None
            and _allow_insecure_link_check(url)
        ):
            return status(
                url, INSECURE
            )  # incomplete Indian .gov.in/.nic.in/.res.in (or www.grants.gov) cert chains
        return type(cause).__name__


def _is_expected(url, code, strict=False):
    if code == 200:
        return True
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if code == 401 and host in LOGIN_FORM_HOSTS:
        return True  # login-gated Google Forms/Drive
    if not strict and code == 403:
        return True
    return False


def main():
    today = datetime.date.today().isoformat()
    active = "--active" in sys.argv
    strict = "--strict" in sys.argv
    rows = []
    for f in ("scraped.json",):
        for c in json.loads((DATA / f).read_text())["calls"]:
            due = c.get("closing_date")
            if c.get("url") and (
                not active
                or (due and due >= today)
                or (not due and c.get("rolling") and not c.get("delisted"))
            ):
                rows.append((f, c["id"], c["url"]))
    urls = sorted({u for _, _, u in rows})
    with concurrent.futures.ThreadPoolExecutor(16) as ex:
        result = dict(zip(urls, ex.map(status, urls)))
    for f, i, u in sorted(rows, key=lambda r: str(result[r[2]])):
        if result[u] != 200:
            print(result[u], f, i, u, sep="\t")
    broken = {u for u in urls if not _is_expected(u, result[u], strict=strict)}
    print(f"{len(urls)} links checked, {len(broken)} broken", file=sys.stderr)
    sys.exit(1 if broken else 0)


if __name__ == "__main__":
    main()
