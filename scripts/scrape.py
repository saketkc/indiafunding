#!/usr/bin/env python3
"""Fetch open funding calls from Indian public, bilateral, philanthropic and global agencies into data/scraped.json.

Standard library only (bare GitHub runner). A failed source keeps its saved calls.

  scrape.py            fetch everything and rewrite data/scraped.json
  scrape.py --selftest run the parser checks, no network
"""

import base64, concurrent.futures, datetime, email.utils, hashlib, html, json, pathlib, re, ssl, sys, time, urllib.error, urllib.parse, urllib.request, xml.etree.ElementTree as ET

OUT = pathlib.Path(__file__).resolve().parent.parent / "data" / "scraped.json"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
MONTHS = {
    m: i
    for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)
}
TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
}
LEGACY_TLS_HOSTS = (
    ".gov.in",
    ".nic.in",
    ".res.in",
    ".igstc.org",
)  # igstc: missing intermediate cert


def _legacy_ssl_context():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    return ctx


def _is_legacy_tls_host(url):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host.endswith(LEGACY_TLS_HOSTS)


def get(url, data=None, headers=None, timeout=45, retries=1):
    req_headers = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers)

    def fetch(context=None):
        return (
            urllib.request.urlopen(req, timeout=timeout, context=context)
            .read()
            .decode("utf-8", "replace")
        )

    last_err = None
    for attempt in range(retries + 1):
        try:
            return fetch()
        except (ssl.SSLError, urllib.error.URLError, TimeoutError, OSError) as e:
            cause = getattr(e, "reason", e)
            if isinstance(cause, ssl.SSLError) and _is_legacy_tls_host(url):
                # some Indian .gov.in/.nic.in/.res.in sites serve incomplete cert chains or need legacy TLS; public pages only
                return fetch(_legacy_ssl_context())
            if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                raise
            last_err = e
            if attempt < retries:
                time.sleep(1.5)
    raise last_err


def post_json(url, payload, timeout=45):
    return get(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=timeout,
    )


def strip_comments(fragment):
    return re.sub(r"<!--.*?-->", " ", fragment or "", flags=re.S)


def text(fragment):
    fragment = strip_comments(fragment)
    fragment = re.sub(r"(?is)<(script|style).*?</\1>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def clean_url(url):
    if not url:
        return url
    parts = urllib.parse.urlsplit(url.strip())
    if not parts.query:
        return url.strip()
    pairs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS
    ]
    return urllib.parse.urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            parts.path,
            urllib.parse.urlencode(pairs),
            parts.fragment,
        )
    )


MONTH_PAT = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
DATE_FORMS = [  # tried in order; group order given by the letters
    (r"\b(20\d\d)[/-](\d{1,2})[/-](\d{1,2})\b", "ymd"),
    (r"\b(\d{1,2})[./-](\d{1,2})[./-](20\d\d)\b", "dmy"),
    (rf"\b(\d{{1,2}})(?:st|nd|rd|th)?[\s-]+{MONTH_PAT}\.?[\s-]+(20\d\d)\b", "dmy"),
    (rf"\b{MONTH_PAT}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\s+(20\d\d)\b", "mdy"),
]


def parse_date(s):
    """Earliest date in s by text position as ISO, else None. All-numeric forms are day-first."""
    s = (s or "").replace(",", " ").replace("\u00a0", " ")
    best = None
    for pat, order in DATE_FORMS:
        for m in re.finditer(pat, s, re.I):
            f = dict(zip(order, m.groups()))
            month = int(f["m"]) if f["m"].isdigit() else MONTHS.get(f["m"][:3].lower())
            if not month:
                continue
            try:
                iso = datetime.date(int(f["y"]), month, int(f["d"])).isoformat()
            except ValueError:
                continue
            if best is None or m.start() < best[0]:
                best = (m.start(), iso)
            break
    return best[1] if best else None


def parse_mdy_date(s):
    """Parse US MM/DD/YYYY numeric dates (e.g. Grants.gov API) into ISO."""
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(20\d\d)\b", s or "")
    if not m:
        return parse_date(s)
    try:
        return datetime.date(
            int(m.group(3)), int(m.group(1)), int(m.group(2))
        ).isoformat()
    except ValueError:
        return None


def parse_rfc2822_date(s):
    if not s:
        return None
    try:
        return email.utils.parsedate_to_datetime(s).date().isoformat()
    except (TypeError, ValueError):
        return parse_date(s)


def parse_unix_date(ts):
    if ts is None or ts == "":
        return None
    try:
        return (
            datetime.datetime.fromtimestamp(int(ts), tz=datetime.timezone.utc)
            .date()
            .isoformat()
        )
    except (TypeError, ValueError, OSError):
        return None


def next_annual_date(day, month, ref=None):
    ref = ref or datetime.date.today()
    for year in (ref.year, ref.year + 1):
        try:
            d = datetime.date(year, month, day)
        except ValueError:
            return None
        if d >= ref:
            return d.isoformat()
    return None


AREAS = [  # up to 3 matching areas (preserving non-generic agency domain default)
    (
        "AI, data & computing",
        r"\bAI\b|artificial intelligence|machine learning|data science|comput|cyber|quantum|semiconductor|digital|open.?source|software|R package|algorithm|trainium|gpu|informatics|bioinformatics",
    ),
    (
        "Health & medicine",
        r"health|medic|clinic|disease|cancer|tubercul|\btb\b|vaccine|diagnos|nutrition|ayush|patient|pharma|drug|one health|antimicrobial|\bamr\b|epidem|pandemic|surveillance|malaria|maternal|\bmental\b|strep|immun|rare disease|antibiotic|therapeut",
    ),
    (
        "Life sciences & biotech",
        r"biotech|\bbio-|biolog|genom|microb|\bcells?\b|single.?cell|spatial.*omics|transcriptom|proteom|cryo.?et|\bstem\b|protein|bioe3|biofuel|biomanufactur|synthetic biology|biosecurity|genetic",
    ),
    (
        "Energy, climate & environment",
        r"energy|climate|carbon|hydrogen|water|environmental|ecosyst|pollution|renewable|solar|methane|battery|sustainab|air quality",
    ),
    ("Agriculture & food", r"agri|crop|food|kisan|farm|veterinar|livestock"),
    ("Space & defence", r"space|defen[cs]e|drone|aerospace"),
    (
        "Mathematics",
        r"mathemat|\bmath\b|matrics|statistic|biostat|probabilit|stochastic",
    ),
    (
        "Social sciences, policy & humanities",
        r"social|policy|humanit|gender|econom|governance",
    ),
    (
        "Entrepreneurship & translation",
        r"startup|start-up|entrepreneur|incubat|commerciali[sz]|translation|patent|innovation fellow",
    ),
]


def area(title, default):
    found = [name for name, pat in AREAS if re.search(pat, title, re.I)]
    if (
        default in ("Health & medicine", "Life sciences & biotech")
        and default not in found
    ):
        found = [default] + found
    return found[:3] if found else [default]


def scheme_type(title):
    for name, pat in [
        (
            "Fellowship",
            r"fellow|associateship|post.?doctoral|\bchair\b|professorship|\bK43\b|investigator network|scholar",
        ),
        (
            "RFP / EoI (commissioned work)",
            r"\bEoI\b|expression of interest|\bRFP\b|\bRFA\b|transfer of technology|request for proposal",
        ),
        ("Challenge / prize", r"challenge|prize|hackathon"),
        (
            "Centre / large programme",
            r"cent(re|er)s? of excellence|\bhubs?\b|\bCoE\b|kendra|network|doctoral networks|cofund",
        ),
        ("Mobility / travel", r"travel|staff exchange|mobility|conference|symposia"),
    ]:
        if re.search(pat, title, re.I):
            return name
    return "Research grant"


# code: (full name, default area, agency_group, default eligibility)
AGENCY = {
    "ANRF": (
        "Anusandhan National Research Foundation",
        "Open / any discipline",
        "Government of India",
        None,
    ),
    "ICMR": (
        "Indian Council of Medical Research",
        "Health & medicine",
        "Government of India",
        None,
    ),
    "DBT": (
        "Department of Biotechnology",
        "Life sciences & biotech",
        "Government of India",
        None,
    ),
    "DST": (
        "Department of Science and Technology",
        "Open / any discipline",
        "Government of India",
        None,
    ),
    "ONLINEDST": (
        "Department of Science and Technology (e-PMS)",
        "Open / any discipline",
        "Government of India",
        "Indian academic & research institutions",
    ),
    "BIRAC": (
        "Biotechnology Industry Research Assistance Council",
        "Life sciences & biotech",
        "Government of India",
        None,
    ),
    "DHR": (
        "Department of Health Research (MoHFW)",
        "Health & medicine",
        "Government of India",
        "Indian academic/medical institutions & researchers",
    ),
    "CSIR": (
        "CSIR Human Resource Development Group (CSIR-HRDG)",
        "Open / any discipline",
        "Government of India",
        "Indian academic institutions & researchers",
    ),
    "ICSSR": (
        "Indian Council of Social Science Research",
        "Social sciences, policy & humanities",
        "Government of India",
        "Indian academic & research institutions",
    ),
    "BRNS": (
        "DAE Board of Research in Nuclear Sciences (BRNS)",
        "Open / any discipline",
        "Government of India",
        "Indian universities, IITs & recognized R&D institutions",
    ),
    "SPARC": (
        "MoE Scheme for Promotion of Academic and Research Collaboration (SPARC)",
        "Open / any discipline",
        "Bilateral / international government",
        "Indian institutions collaborating with foreign partner universities",
    ),
    "IA": (
        "DBT/Wellcome Trust India Alliance",
        "Health & medicine",
        "Foundation / philanthropy",
        "Researchers hosted at eligible non-profit institutions in India",
    ),
    "BFI": (
        "Blockchain For Impact (BFI-BIOME)",
        "Health & medicine",
        "Foundation / philanthropy",
        "Indian biomedical/health researchers & partner institutes",
    ),
    "IHF": (
        "India Health Fund (Tata Trusts & Global Fund)",
        "Health & medicine",
        "Foundation / philanthropy",
        "Researchers, innovators & organisations working in India / APAC",
    ),
    "CZI": (
        "Chan Zuckerberg Initiative",
        "Life sciences & biotech",
        "Foundation / philanthropy",
        "Global / non-US non-profit & academic institutions (check per RFA; FCRA/ED)",
    ),
    "BIOHUB": (
        "Biohub (CZ Biohub Network)",
        "Life sciences & biotech",
        "Foundation / philanthropy",
        "Global / non-US non-profit & academic institutions (check per RFA; FCRA/ED)",
    ),
    "BISWAS": (
        "Biswas Family Foundation",
        "AI, data & computing",
        "Foundation / philanthropy",
        "Academic researchers worldwide (non-US via ED or US 501(c)(3) fiscal sponsor)",
    ),
    "EVINDIA": (
        "Emergent Ventures India (Mercatus Center)",
        "Open / any discipline",
        "Foundation / philanthropy",
        "Individuals or small teams (age 13+) worldwide with ambitious ideas impacting India (no AI-written applications)",
    ),
    "WELLCOME": (
        "Wellcome Trust",
        "Health & medicine",
        "Foundation / philanthropy",
        "LMIC / South Asia or global eligible (verify India Alliance routing for Discovery)",
    ),
    "COEFF": (
        "Coefficient Giving (formerly Open Philanthropy)",
        "Open / any discipline",
        "Foundation / philanthropy",
        "Global researchers & organisations (LMIC/global health & AI safety)",
    ),
    "GC": (
        "Global Grand Challenges (Gates Foundation & partners)",
        "Health & medicine",
        "Foundation / philanthropy",
        "Global / LMIC & Indian institutions explicitly eligible",
    ),
    "GCC": (
        "Grand Challenges Canada",
        "Health & medicine",
        "Foundation / philanthropy",
        "LMIC / global health innovators & research institutions (check region per RFP)",
    ),
    "CEPI": (
        "Coalition for Epidemic Preparedness Innovations",
        "Health & medicine",
        "Foundation / philanthropy",
        "Global research organisations & vaccine/biotech developers (incl. India)",
    ),
    "IDRC": (
        "International Development Research Centre (Canada)",
        "Open / any discipline",
        "Bilateral / international government",
        "LMIC / Global South research institutions (verify region per call)",
    ),
    "ICGEB": (
        "International Centre for Genetic Engineering and Biotechnology",
        "Life sciences & biotech",
        "Bilateral / international government",
        "ICGEB Member States (India is a host/member state)",
    ),
    "EMBO": (
        "European Molecular Biology Organization (EMBO)",
        "Life sciences & biotech",
        "Bilateral / international government",
        "Independent life-science group leaders in India (first 6 years; India is an Associate Member State)",
    ),
    "HFSP": (
        "Human Frontier Science Program (HFSP)",
        "Life sciences & biotech",
        "Bilateral / international government",
        "India is a full HFSP member country (via DBT); Indian PIs eligible to lead or join international teams",
    ),
    "WELLCOMELEAP": (
        "Wellcome Leap",
        "Health & medicine",
        "Foundation / philanthropy",
        "Open globally to universities & research institutions worldwide (incl. India under MARFA)",
    ),
    "SIMONS": (
        "Simons Foundation",
        "Open / any discipline",
        "Foundation / philanthropy",
        "Verified non-US / international institutions eligible (excludes US-only Simons RFAs)",
    ),
    "CEFIPRA": (
        "Indo-French Centre for Promotion of Advanced Research (CEFIPRA)",
        "Open / any discipline",
        "Bilateral / international government",
        "Indo-French collaborative teams (Indian & French PIs)",
    ),
    "SLOAN": (
        "Alfred P. Sloan Foundation",
        "Open / any discipline",
        "Foundation / philanthropy",
        "Academic & non-profit researchers worldwide (verify per open call)",
    ),
    "FOGARTY": (
        "NIH Fogarty International Center",
        "Health & medicine",
        "Bilateral / international government",
        "LMIC / US-LMIC collaborations (note NIH NOT-OD-25-104 linked foreign award rules)",
    ),
    "NIH": (
        "National Institutes of Health (via Grants.gov)",
        "Health & medicine",
        "Bilateral / international government",
        "Direct foreign (non-US) organizations eligible to apply (verify NIH Guide & NOT-OD-25-104)",
    ),
    "HORIZON": (
        "European Commission — Horizon Europe",
        "Health & medicine",
        "Bilateral / international government",
        "Requires 3-country consortium with ≥1 EU Member State; Indian entities participate via Indian co-funding (DBT/DST/ANRF) unless covered by ratified association or topic-level EU funding",
    ),
    "RCONSORTIUM": (
        "R Consortium (ISC Grants)",
        "AI, data & computing",
        "Industry / CSR",
        "Open globally to individuals/teams advancing R infrastructure",
    ),
    "NUMFOCUS": (
        "NumFOCUS (Small Development Grants)",
        "AI, data & computing",
        "Foundation / philanthropy",
        "Open globally to contributors of NumFOCUS-sponsored/affiliated scientific Python/Julia/R projects",
    ),
    "OS4SCIENCE": (
        "Open Source for Science Fund (Renaissance Philanthropy)",
        "AI, data & computing",
        "Foundation / philanthropy",
        "Universities, non-profits & fiscal sponsors worldwide (incl. India; mature OSS with adoption; FCRA/ED)",
    ),
    "CATALYST": (
        "Research Software Catalyst Fund (Schmidt Sciences / Fulcrum)",
        "AI, data & computing",
        "Foundation / philanthropy",
        "Individuals, informal teams, universities & non-profits worldwide (incl. India; up to 10% indirects)",
    ),
    "CURIOSS": (
        "CURIOSS Academic Open Source Funding Directory",
        "AI, data & computing",
        "Foundation / philanthropy",
        "Filtered strictly to Global / Worldwide open-source research software calls (verify funder terms)",
    ),
    "FLOSSFUND": (
        "FLOSS/fund (Zerodha)",
        "AI, data & computing",
        "Industry / CSR",
        "Individuals, teams & organisations worldwide (incl. India; no FCRA hurdle; established FLOSS projects via funding.json)",
    ),
    "FOSSUNITED": (
        "FOSS United",
        "AI, data & computing",
        "Foundation / philanthropy",
        "Individuals, students, maintainers & organisations in India building FOSS (INR grants; no FCRA needed)",
    ),
    "SOVEREIGNTECH": (
        "Sovereign Tech Agency (Sovereign Tech Fund)",
        "AI, data & computing",
        "Bilateral / international government",
        "Maintainers & organisations worldwide (incl. India) for mature foundational open-source infrastructure (>€50K; no prototypes)",
    ),
    "NLNET": (
        "NLnet Foundation",
        "AI, data & computing",
        "Foundation / philanthropy",
        "Open globally, but EU-funded streams require a strong European dimension (best with EU co-maintainers or EU users)",
    ),
    "AMAZON": (
        "Amazon Research Awards",
        "AI, data & computing",
        "Industry / CSR",
        "Full-time faculty at accredited universities worldwide (incl. India)",
    ),
    "GOOGLE": (
        "Google Academic Research Awards",
        "AI, data & computing",
        "Industry / CSR",
        "Full-time professors at degree-granting universities worldwide (incl. India)",
    ),
    "IGSTC": (
        "Indo-German Science & Technology Centre (IGSTC)",
        "Open / any discipline",
        "Bilateral / international government",
        "Indian + German partners from academia/research labs and industry (paired applications)",
    ),
    "IBRO": (
        "International Brain Research Organization (IBRO)",
        "Life sciences & biotech",
        "Foundation / philanthropy",
        "Neuroscientists worldwide; check region per call",
    ),
    "BMF": (
        "Biocodex Microbiota Foundation",
        "Life sciences & biotech",
        "Industry / CSR",
        "MDs, PhDs & PharmDs in any country through a university, hospital or research institution",
    ),
    "TBD": (
        "Tiny Blue Dot Foundation",
        "Life sciences & biotech",
        "Foundation / philanthropy",
        "Universities & non-profit research institutions in any country (except sanctioned ones); PI with MD/PhD",
    ),
    "DOP": (
        "Department of Pharmaceuticals (MoCF)",
        "Health & medicine",
        "Government of India",
        "For-profit Indian pharma/MedTech companies, startups & MSMEs (Section 8 non-profits excluded; academia eligible as collaborators only)",
    ),
    "UNITAID": (
        "Unitaid",
        "Health & medicine",
        "Bilateral / international government",
        "Global South lead implementers (incl. India) for large-scale implementation consortia (~$12.5M; clinical trials & small pilots out of scope)",
    ),
    "GACD": (
        "Global Alliance for Chronic Diseases (GACD)",
        "Health & medicine",
        "Bilateral / international government",
        "Implementation science teams in LMICs; ICMR requires mandatory joint co-funding with at least one other GACD funding agency",
    ),
    "CUREPSP": (
        "CurePSP",
        "Health & medicine",
        "Foundation / philanthropy",
        "Academic & biotech investigators worldwide (full-time faculty / employees; non-US eligible)",
    ),
    "RUNX1": (
        "RUNX1 Research Program (with ALSF)",
        "Health & medicine",
        "Foundation / philanthropy",
        "Early-career scientists at non-profit institutions worldwide (incl. non-US / India; within 5 yrs of first faculty appointment)",
    ),
    "RAINWATER": (
        "Rainwater Charitable Foundation",
        "Health & medicine",
        "Foundation / philanthropy",
        "Academic, non-profit & biotech PIs worldwide working on primary tauopathies (non-US entities execute IRS Expenditure Responsibility)",
    ),
    "TARGETALS": (
        "Target ALS",
        "Health & medicine",
        "Foundation / philanthropy",
        "Academic & industry investigators working worldwide in collaborative ALS consortia (verify industry-lead requirement per call)",
    ),
    "FFB": (
        "Foundation Fighting Blindness",
        "Health & medicine",
        "Foundation / philanthropy",
        "Researchers & clinician-scientists worldwide (non-US / India verified in FY27 guidelines; CDA requires M.D./D.O./O.D. or foreign equiv.)",
    ),
    "CUREALZ": (
        "Cure Alzheimer's Fund",
        "Health & medicine",
        "Foundation / philanthropy",
        "Not-for-profit academic & research institutions worldwide (incl. India) studying Alzheimer's disease",
    ),
    "AOS": (
        "American Ornithological Society (AOS)",
        "Life sciences & biotech",
        "Foundation / philanthropy",
        "Early-career ornithologists worldwide (PhD ≤10 yrs; Indian citizens exempt from AOS membership — local society suffices; tenure-track faculty at Ph.D.-granting institutions NOT eligible)",
    ),
    "MBZFUND": (
        "Mohamed bin Zayed Species Conservation Fund",
        "Life sciences & biotech",
        "Foundation / philanthropy",
        "Conservation researchers & practitioners worldwide (in situ plant, animal & fungi conservation, incl. India)",
    ),
    "ISNEPH": (
        "International Society of Nephrology (ISN)",
        "Health & medicine",
        "Foundation / philanthropy",
        "ISN full members based in World Bank LIC/LMIC/UMIC countries (incl. India)",
    ),
    "PANTHERA": (
        "Panthera",
        "Life sciences & biotech",
        "Foundation / philanthropy",
        "Conservation researchers worldwide studying wild small cat species (incl. 5 Indian priority species)",
    ),
    "MARKFOUNDATION": (
        "The Mark Foundation for Cancer Research",
        "Health & medicine",
        "Foundation / philanthropy",
        "Non-profit academic & research institutions worldwide (U.S. and non-U.S. / India explicitly eligible)",
    ),
    "OCRA": (
        "Ovarian Cancer Research Alliance (OCRA)",
        "Health & medicine",
        "Foundation / philanthropy",
        "Researchers at educational & non-profit institutions worldwide (incl. India) studying ovarian & gynecologic cancers",
    ),
    "WCR": (
        "Worldwide Cancer Research",
        "Health & medicine",
        "Foundation / philanthropy",
        "Independent researchers at non-profit research institutions worldwide (incl. India)",
    ),
    "WCRF": (
        "World Cancer Research Fund International (WCRF)",
        "Health & medicine",
        "Foundation / philanthropy",
        "Researchers at universities & non-profit research institutions anywhere in the world (incl. India)",
    ),
    "CGC": (
        "Cancer Grand Challenges",
        "Health & medicine",
        "Foundation / philanthropy",
        "Global interdisciplinary cancer research teams (≤70% activity/funding in any single country; India can lead or co-lead)",
    ),
    "ASH": (
        "American Society of Hematology (ASH)",
        "Health & medicine",
        "Foundation / philanthropy",
        "Early-career hematologists outside US/Canada (incl. India; requires local + global mentor & ASH membership; LMICs eligible for membership grant & $20k Explorer Pathway)",
    ),
    "LEDUCQ": (
        "Leducq Foundation",
        "Health & medicine",
        "Foundation / philanthropy",
        "International networks worldwide (≥3 institutions & 2 Network Coordinators on different continents, incl. India)",
    ),
    "ASF": (
        "Autism Science Foundation (ASF)",
        "Health & medicine",
        "Foundation / philanthropy",
        "Researchers at US & non-US universities/non-profits worldwide (incl. India) studying autism",
    ),
    "ESCMID": (
        "European Society of Clinical Microbiology and Infectious Diseases (ESCMID)",
        "Health & medicine",
        "Foundation / philanthropy",
        "Early-career researchers worldwide (≤8 yrs post-PhD / ≤5 yrs post-specialty; ESCMID LMIC membership €7/yr for India)",
    ),
    "GFI": (
        "The Good Food Institute (GFI)",
        "Agriculture & food",
        "Foundation / philanthropy",
        "Academic, non-profit & industry researchers worldwide (incl. India) advancing open-access alternative protein research",
    ),
    "IMPETUS": (
        "Impetus Grants (Norn Group)",
        "Life sciences & biotech",
        "Foundation / philanthropy",
        "Academic, non-profit & unaffiliated researchers worldwide (except US-sanctioned countries; incl. India) working on aging & longevity",
    ),
    "BGCI": (
        "Botanic Gardens Conservation International (BGCI)",
        "Life sciences & biotech",
        "Foundation / philanthropy",
        "Botanic gardens, arboreta & seed banks worldwide (incl. India; BGCI membership required before disbursement)",
    ),
}


def call(
    agency,
    title,
    url,
    opening,
    closing,
    note=None,
    *,
    eligibility=None,
    total_funding=None,
    duration=None,
    rolling=False,
    areas=None,
    stype=None,
):
    title = re.sub(r"\s+", " ", title).strip(" .")
    agency_name, default_area, agency_group, default_elig = AGENCY[agency]
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    if len(slug) > 70:  # long titles often share a prefix
        slug = slug[:63] + "-" + hashlib.md5(title.encode()).hexdigest()[:6]
    rec = {
        "id": f"{agency.lower()}-{slug}",
        "title": title,
        "agency_code": agency,
        "agency": agency_name,
        "agency_group": agency_group,
        "scheme_type": stype or scheme_type(title),
        "areas": areas or area(title, default_area),
        "opening_date": opening,
        "closing_date": closing,
        "deadline_note": note,
        "url": clean_url(url),
        "source": "scraper:" + agency,
    }
    elig = eligibility if eligibility is not None else default_elig
    if elig:
        rec["eligibility"] = elig
    if total_funding:
        rec["total_funding"] = total_funding
    if duration:
        rec["duration"] = duration
    if rolling:
        rec["rolling"] = True
    return rec


# ---------------------------------------------------------------------------
# Indian public agencies
# ---------------------------------------------------------------------------


def parse_anrf(js):
    out = []
    for name, code, start, end, path in re.findall(
        r'\[\s*"([^"]+)",\s*"([^"]*)",\s*"([^"]*)",\s*"([^"]*)",\s*"([^"]*)"\s*\]', js
    ):
        name = name.replace("\u200b", "")
        out.append(
            call(
                "ANRF",
                name,
                urllib.parse.urljoin(SOURCES["ANRF"]["url"], path),
                parse_date(start),
                parse_date(end),
            )
        )
    return out


def parse_icmr(page):
    out = []
    body = page[page.find("<tbody") :]
    for row in re.findall(r"<tr>(.*?)</tr>", body, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) < 3:
            continue
        raw_title = text(cells[1])
        title = re.sub(r"\s*\(?\s*Last Date[^:]*:.*$", "", raw_title, flags=re.I)
        links = re.findall(r'href="([^"]+)"', "".join(cells[3:]))
        url = urllib.parse.urljoin(SOURCES["ICMR"]["url"], links[0] if links else "")
        note = "Extended" if re.search(r"extended", raw_title, re.I) else None
        last = re.search(
            r"Last Date.*$", raw_title, re.I
        )  # date column is sometimes empty
        closing = parse_date(text(cells[2])) or (
            parse_date(last.group(0)) if last else None
        )
        out.append(call("ICMR", title, url, None, closing, note))
    return out


DBT_CALL = re.compile(
    r"call for|proposal|letter of intent|\bLoI\b|\bRFP|fellowship|programme|program\b|challenge|award",
    re.I,
)
DBT_NOT = re.compile(
    r"result|shortlist|recruit|(?<!rolling\s)advertisement|advt|vacancy|\bpost\b|position|winner|cut-off|order no|\brti\b|manual|guidelines for engagement|nomenclature|list of|training programme|selected|corrigendum to the result",
    re.I,
)


def parse_dbt(raw):
    out = []
    for x in json.loads(raw):
        title = x.get("title") or ""
        if (
            not DBT_CALL.search(title)
            or DBT_NOT.search(title)
            or re.search(r"\(Hindi\)|[\u0900-\u097F]", title)
        ):
            continue
        url = x.get("file_url") or "/"
        if url.startswith("/"):
            url = urllib.parse.urljoin(SOURCES["DBT"]["url"], urllib.parse.quote(url))
        # end_date is when the notice leaves the DBT listing; the deadline can differ
        out.append(
            call(
                "DBT",
                title,
                url,
                parse_date(x.get("start_date")),
                parse_date(x.get("end_date")),
                "Closing date is the DBT listing's end date; confirm in the call PDF",
            )
        )
    return out


# Stop lookahead at a sentence break (period + space), except after month abbreviations like "Dec. 15, 2026"
_NOT_SENT = (
    r"(?:(?!(?<!\b(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Oct|Nov|Dec))(?<!\bSept)\.\s).)"
)
DEADLINE = re.compile(
    rf"(?:last date|deadline|closing date|close[sd]? on|on or before|latest by|(?:extended|open|accept\w*|valid)\s+up\s?to|\bupto\b|\btill\b|\buntil\b|apply by|submit(?:ted)? by|due(?: date)?|submission{_NOT_SENT}{{0,30}}by){_NOT_SENT}{{0,180}}",
    re.I,
)


def parse_dst(raw):
    out = []
    for p in json.loads(raw).get("posts", []):
        acf = p.get("acf_data") or {}
        title = acf.get("title") or p.get("post_title") or ""
        body = text(acf.get("long_description") or acf.get("description") or "")
        closing, note = None, "No deadline found on the DST listing; open the call page"
        rng = re.search(
            r"during\s+([\d./-]+\d{4})\s+to\s+([\d./-]+\d{4})", title + " " + body
        )
        if rng:
            closing, note = parse_date(rng.group(2)), None
        else:
            for m in DEADLINE.finditer(body):
                d = parse_date(m.group(0))
                if d:
                    closing, note = (
                        d,
                        "Deadline read from the call description; confirm on the call page",
                    )
                    break
        opening = (
            parse_date(rng.group(1)) if rng else (p.get("post_date") or "")[:10] or None
        )
        # detail route ends in base64("id-<ID>") reversed, padding dropped
        token = base64.b64encode(f"id-{p['ID']}".encode()).decode().rstrip("=")[::-1]
        slug = p.get("post_slug") or p.get("post_name")
        if not slug:
            continue
        url = f"https://www.dst.gov.in/offerings/initiative/details/{slug}-{token}"
        out.append(call("DST", title, url, opening, closing, note))
    return out


def fetch_dst(url):
    first = json.loads(get(url))
    posts = list(first.get("posts", []))
    total_pages = min(int(first.get("total_pages") or 1), 10)
    for page in range(2, total_pages + 1):
        paged = re.sub(r"page=\d+", f"page={page}", url)
        posts.extend(json.loads(get(paged)).get("posts", []))
    return json.dumps({"posts": posts})


def parse_birac(page):
    out = []
    for href, title, rest in re.findall(
        r'<a href="(cfp_view\.php[^"]+)"[^>]*>(.*?)</a>(.*?)</td>', page, re.S
    ):
        o = re.search(r"Opens on\s*([^<]+)", rest)
        c = re.search(r"Last Date of Submission\s*([^<]+)", rest)
        out.append(
            call(
                "BIRAC",
                text(title),
                urllib.parse.urljoin(SOURCES["BIRAC"]["url"], html.unescape(href)),
                parse_date(o.group(1)) if o else None,
                parse_date(c.group(1)) if c else None,
            )
        )
    return out


DHR_CALL = re.compile(
    r"call for|fellowship|grant|proposal|extension of.*last date|last date of receipt",
    re.I,
)
DHR_NOT = re.compile(
    r"declaration of result|result[s_ ]|interim report|webinar|guidelines|cut-off|shortlist|selected|\bfaqs?\b|workshop|tentative.*timeline|gazette|online basic course|steps to apply|north.?east|\.(?:png|jpe?g)$",
    re.I,
)


def parse_dhr(page):
    clean_page = strip_comments(page)
    if (
        "uploads/advertisement" not in clean_page
        and "schemes.dhr.gov.in" not in clean_page.lower()
    ):
        raise ValueError("DHR page layout changed: missing advertisement markers")
    out = []
    seen = set()
    min_yr = datetime.date.today().year
    for href, raw in re.findall(
        r'<a[^>]+href="([^"]*uploads/advertisement[^"]+)"[^>]*>(.*?)</a>',
        clean_page,
        re.S | re.I,
    ):
        title = re.sub(r"^\*+\s*", "", text(raw))
        if (
            not title
            or href in seen
            or not DHR_CALL.search(title)
            or DHR_NOT.search(title)
            or DHR_NOT.search(href)
        ):
            continue
        seen.add(href)
        closing = None
        for m in DEADLINE.finditer(title):
            closing = parse_date(m.group(0))
            if closing:
                break
        if not closing:
            closing = parse_date(title) or parse_date(href.replace("_", " "))
        # Skip undated stale prior-year advertisements (e.g. 2021-22 / 2025-26) using dynamic current year
        if not closing:
            yrs = [int(y) for y in re.findall(r"\b(20\d\d)\b", title + " " + href)]
            fy_short = [
                2000 + int(y)
                for y in re.findall(r"(?:^|[^0-9])(\d{2})-\d{2}(?:[^0-9]|$)", href)
                if 15 <= int(y) <= 40
            ]
            all_yrs = yrs + fy_short
            if all_yrs and max(all_yrs) < min_yr:
                continue
        note = (
            "Extended"
            if re.search(r"extension|extended", title + " " + href, re.I)
            else None
        )
        clean_title = re.sub(
            r"\s*(?:last date|upto|up to)\s*[:\-]?\s*[\d./-]+\s*(?:\([^)]*\))?.*$",
            "",
            title,
            flags=re.I,
        )
        url = urllib.parse.urljoin(
            "https://schemes.dhr.gov.in/",
            urllib.parse.quote(href.strip(), safe=":/?&=%"),
        )
        out.append(call("DHR", clean_title or title, url, None, closing, note))
    return out


CSIR_CALL = re.compile(
    r"direct\s*-?\s*srf|aspire|bhatnagar fellowship|extramural research|call for (?:proposal|nomination|application)",
    re.I,
)
CSIR_NOT = re.compile(
    r"result|walk-in|interview|income tax|investment document|net exam|ugc-net|jrf-net|disbursal|bills online|attendance|contingency|onboarding|newfms|fellow ams|vigyan puraskar",
    re.I,
)


def parse_csir(page):
    clean_page = strip_comments(page)
    if "csirhrdg" not in clean_page.lower() and "CSIR" not in clean_page:
        raise ValueError("CSIR-HRDG page layout changed")
    out = []
    seen = set()
    min_yr = datetime.date.today().year
    for href, raw in re.findall(
        r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', clean_page, re.S | re.I
    ):
        if "/Home/Index/1/Default/" in href:
            continue  # static sidebar menu link
        title = text(raw)
        if (
            len(title) < 18
            or title in seen
            or not CSIR_CALL.search(title)
            or CSIR_NOT.search(title)
        ):
            continue
        seen.add(title)
        url = urllib.parse.urljoin(
            "https://csirhrdg.res.in/", html.unescape(href.strip())
        )
        rng = re.search(
            r"(\d{1,2}\s+[A-Za-z]+\.?(?:\s+20\d\d)?)\s*(?:to|-|–)\s*(\d{1,2}\s+[A-Za-z]+\.?,?\s+20\d\d)",
            title,
        )
        opening = closing = None
        if rng:
            closing = parse_date(rng.group(2))
            y = closing[:4] if closing else ""
            opening = parse_date(
                rng.group(1)
                if re.search(r"20\d\d", rng.group(1))
                else f"{rng.group(1)} {y}"
            )
        else:
            closing = parse_date(title)
        # Drop undated past-year calls (e.g., 2020-2025)
        yrs = [int(y) for y in re.findall(r"\b(20\d\d)\b", title)]
        if not closing and yrs and max(yrs) < min_yr:
            continue
        note = "Confirm open window on CSIR-HRDG portal" if not closing else None
        out.append(call("CSIR", title, url, opening, closing, note))
    return out


def parse_onlinedst(page):
    clean_page = strip_comments(page)
    if (
        "onlinedst" not in clean_page.lower()
        and "Programme or Scheme" not in clean_page
    ):
        raise ValueError("OnlineDST page layout changed")
    out = []
    seen = set()
    for m in re.finditer(r"<table[^>]*>(.*?)</table>", clean_page, re.S | re.I):
        tb = m.group(1)
        tb_txt = text(tb)
        if "Programme or Scheme" not in tb_txt:
            continue
        prev_end = clean_page.rfind("</table>", 0, m.start())
        start_idx = max(prev_end + 8 if prev_end >= 0 else 0, m.start() - 400)
        before = text(clean_page[start_idx : m.start()])
        is_year_round = bool(
            re.search(r"throughout the year|round the year", before, re.I)
        )
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tb, re.S | re.I):
            cells = [
                text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)
            ]
            if len(cells) < 2:
                continue
            title = cells[1]
            if not title or re.search(
                r"no call for proposals|programme or scheme", title, re.I
            ):
                continue
            if title in seen:
                continue
            seen.add(title)
            opening = parse_date(cells[3]) if len(cells) >= 4 else None
            closing = parse_date(cells[4]) if len(cells) >= 5 else None
            hrefs = re.findall(r'href="(https?://[^"]+)"', tr)
            url = hrefs[0] if hrefs else SOURCES["ONLINEDST"]["url"]
            div = cells[2] if len(cells) >= 3 else ""
            note = (
                f"Proposals invited throughout the year on DST e-PMS ({div})"
                if is_year_round and not closing
                else (f"DST e-PMS ({div})" if div else None)
            )
            out.append(
                call(
                    "ONLINEDST",
                    title,
                    url,
                    opening,
                    closing,
                    note,
                    rolling=is_year_round and not closing,
                )
            )
    return out


def fetch_brns(url):
    index = get(url)
    clean_page = strip_comments(index)
    details = {}
    hrefs = []
    for m in re.finditer(
        r'<a[^>]+href="(content_details\.php[^"]+)"[^>]*>(.*?)</a>',
        clean_page,
        re.S | re.I,
    ):
        href, raw_t = m.group(1), m.group(2)
        title = text(raw_t)
        if not title or href in details:
            continue
        if not re.search(
            r"call for|coordinated research|co-ordinated research|proposal|grant|fellowship",
            title,
            re.I,
        ) or re.search(r"vacancy|survey|important announcement|result", title, re.I):
            continue
        if href not in hrefs:
            hrefs.append(href)
    for href in hrefs[:8]:
        try:
            details[href] = get(
                urllib.parse.urljoin(url, html.unescape(href)), timeout=20
            )
        except Exception:
            details[href] = ""
    return json.dumps({"index": index, "details": details})


def parse_brns(raw):
    if raw.lstrip().startswith("{"):
        env = json.loads(raw)
        page = env.get("index") or ""
        details = env.get("details") or {}
    else:
        page, details = raw, {}
    clean_page = strip_comments(page)
    if (
        "brns" not in clean_page.lower()
        and "Coordinated Research Projects" not in clean_page
    ):
        raise ValueError("BRNS page layout changed")
    out = []
    seen = set()
    for m in re.finditer(
        r'<a[^>]+href="(content_details\.php[^"]+)"[^>]*>(.*?)</a>',
        clean_page,
        re.S | re.I,
    ):
        href, raw_t = m.group(1), m.group(2)
        title = text(raw_t)
        if not title or href in seen:
            continue
        if not re.search(
            r"call for|coordinated research|co-ordinated research|proposal|grant|fellowship",
            title,
            re.I,
        ):
            continue
        if re.search(r"vacancy|survey|important announcement|result", title, re.I):
            continue
        seen.add(href)
        after = clean_page[m.end() : m.end() + 260].split("</li>")[0]
        opening = closing = None
        for dm in DEADLINE.finditer(text(after)):
            closing = parse_date(dm.group(0))
            if closing:
                break
        det = text(strip_comments(details.get(href) or ""))
        if det:
            om = re.search(r"Announced\s+on\s*[:\-]?\s*([^\n]{6,40})", det, re.I)
            if om:
                opening = parse_date(om.group(1))
            if not closing:
                for dm in DEADLINE.finditer(det):
                    closing = parse_date(dm.group(0))
                    if closing:
                        break
        url = urllib.parse.urljoin("https://brns.res.in/", html.unescape(href))
        out.append(call("BRNS", title, url, opening, closing))
    return out


def parse_sparc(page):
    clean_page = strip_comments(page)
    if "SPARC" not in clean_page:
        raise ValueError("SPARC page layout changed")
    plain = text(clean_page)
    if re.search(r"Proposal submission presently closed", plain, re.I):
        return []
    closing = None
    for dm in DEADLINE.finditer(plain):
        closing = parse_date(dm.group(0))
        if closing:
            break
    if not closing and not re.search(
        r"call\s+(?:is\s+)?open|proposals?\s+(?:are\s+)?invited|apply\s+now|last\s+date",
        plain,
        re.I,
    ):
        return []
    m = re.search(r"(SPARC\s+Phase\s+[0-9A-Za-z]+[^.]{0,120})", plain, re.I)
    title = m.group(1).strip() if m else "SPARC Call for Proposals"
    return [
        call(
            "SPARC",
            title,
            SOURCES["SPARC"]["url"],
            None,
            closing,
            "Open on SPARC portal; confirm deadline & guidelines"
            if not closing
            else None,
        )
    ]


ICSSR_CALL = re.compile(
    r"call for|fellowship|research project|collaborative research|proposal|grant|extension of deadline",
    re.I,
)
ICSSR_NOT = re.compile(
    r"submission of papers|research article|advisory|result|shortlist|vacancy|recruitment|walk-in",
    re.I,
)


def parse_icssr(page):
    if "icssr.org" not in page.lower() and "ICSSR" not in page:
        raise ValueError("ICSSR page layout changed")
    out = []
    seen = set()
    for href, raw in re.findall(
        r'<a[^>]+href="(/announcements/[^"]+)"[^>]*>(.*?)</a>', page, re.S | re.I
    ):
        title = text(raw)
        if (
            not title
            or href in seen
            or not ICSSR_CALL.search(title)
            or ICSSR_NOT.search(title)
        ):
            continue
        seen.add(href)
        closing = parse_date(title)
        note = (
            "Extended"
            if re.search(r"extension|extended", title, re.I)
            else (
                "Confirm deadline on ICSSR announcement page" if not closing else None
            )
        )
        out.append(
            call(
                "ICSSR",
                title,
                urllib.parse.urljoin("https://icssr.org", href),
                None,
                closing,
                note,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Indian & Joint Philanthropies
# ---------------------------------------------------------------------------


def parse_india_alliance(raw):
    doc = json.loads(raw)
    if not doc.get("success") or "Data" not in (doc.get("extras") or {}):
        raise ValueError("India Alliance API schema changed")
    out = []
    for cat in doc["extras"]["Data"]:
        cat_title = (cat.get("Title") or "").strip()
        if cat_title in ("FAQs", "Competitions at a Glance"):
            continue
        for info in cat.get("All_Content_Information") or []:
            body = text(info.get("Content_Body") or "")
            title = (info.get("Content_Title") or cat_title or "").strip()
            if not title or len(body) < 80:
                continue
            closing = None
            for m in DEADLINE.finditer(body):
                closing = parse_date(m.group(0))
                if closing:
                    break
            note = (
                "Phase III scheme — periodic annual rounds; confirm next launch date on India Alliance portal"
                if not closing
                else "Phase III deadline read from India Alliance API; confirm active round"
            )
            url = "https://www.indiaalliance.org/phase-iii/competitions"
            out.append(
                call(
                    "IA",
                    f"India Alliance Phase III: {title}",
                    url,
                    None,
                    closing,
                    note,
                )
            )
    return out


def parse_bfi(page):
    if "Request for Proposal" not in page and "BFI" not in page:
        raise ValueError("BFI open-call layout changed")
    out = []
    seen = set()
    # Webflow cards use class="post_content_block" with availability field Current vs Archive
    for blk in page.split('class="post_content_block"')[1:]:
        chunk = blk[:2500]
        hm = re.search(r'class="post_content_heading"[^>]*>(.*?)</div>', chunk, re.S)
        if not hm:
            continue
        title = text(hm.group(1))
        if not title or title in seen:
            continue
        avail = re.search(
            r'fs-cmsfilter-field="availability"[^>]*>(.*?)</div>', chunk, re.S
        )
        if avail and re.search(r"archive|previous|closed", text(avail.group(1)), re.I):
            continue
        if not avail and not re.search(r"\bCurrent\b", text(chunk), re.I):
            continue
        seen.add(title)
        dm = re.search(r'class="text-block-13"[^>]*>(.*?)</div>', chunk, re.S)
        opening = parse_date(text(dm.group(1))) if dm else None
        links = [
            u
            for u in re.findall(r'href="(https?://[^"]+)"', chunk)
            if not u.endswith(".svg")
            and "cdn.prod.website-files.com/66475371db66a8037635ff04" not in u
        ]
        url = links[0] if links else "https://blockchainforimpact.in/open-call"
        closing = None
        for m in DEADLINE.finditer(text(chunk)):
            closing = parse_date(m.group(0))
            if closing:
                break
        is_rolling = closing is None
        out.append(
            call(
                "BFI",
                title,
                url,
                opening,
                closing,
                "Open current call on BFI-BIOME portal; confirm closing date in RFP PDF"
                if is_rolling
                else None,
                rolling=is_rolling,
            )
        )
    return out


def parse_ihf(page):
    if "Request for Proposals" not in page and "indiahealthfund" not in page.lower():
        raise ValueError("IHF RFP page layout changed")
    out = []
    body = page[page.find("</header>") :] if "</header>" in page else page
    seen = set()
    # Each RFP lives in an e-con-inner block with an elementor-heading-title and a Know More button
    for blk in body.split('class="e-con-inner"')[1:]:
        chunk = blk[:3000]
        if "Know More" not in chunk:
            continue
        hm = re.search(
            r'class="elementor-heading-title[^"]*"[^>]*>(.*?)</h[2-5]>',
            chunk,
            re.S | re.I,
        )
        lm = re.search(
            r'<a[^>]+href="(https?://[^"]+)"[^>]*>[^<]*(?:<span[^>]*>\s*)*Know More',
            chunk,
            re.S | re.I,
        )
        if not hm or not lm:
            continue
        title = text(hm.group(1))
        href = lm.group(1)
        if (
            not title
            or title.lower() == "request for proposals"
            or "(CLOSED)" in title.upper()
            or title in seen
        ):
            continue
        seen.add(title)
        closing = None
        for m in DEADLINE.finditer(title):
            closing = parse_date(m.group(0))
            if closing:
                break
        out.append(
            call(
                "IHF",
                title,
                href,
                None,
                closing,
                "Listed as open on India Health Fund RFP page; check PDF for deadline"
                if not closing
                else None,
            )
        )
    return out


# ---------------------------------------------------------------------------
# International Science, Single-Cell & Fast-Grant Philanthropies
# ---------------------------------------------------------------------------


CZI_SKIP = re.compile(
    r"housing|community fund|education|local|san mateo|bay area|criminal justice|immigration",
    re.I,
)


def parse_czi(raw):
    items = json.loads(raw)
    if not isinstance(items, list) or not items:
        raise ValueError("CZI WP REST API returned unexpected payload")
    out = []
    min_date = (datetime.date.today() - datetime.timedelta(days=450)).isoformat()
    for x in items:
        title = text((x.get("title") or {}).get("rendered") or "")
        link = x.get("link") or ""
        pub = (x.get("date") or "")[:10] or None
        if not title or not link or CZI_SKIP.search(title):
            continue
        if pub and pub < min_date:
            continue
        yoast = x.get("yoast_head_json") or {}
        desc = text(
            (x.get("content") or {}).get("rendered") or yoast.get("description") or ""
        )
        closing = None
        for m in DEADLINE.finditer(desc):
            closing = parse_date(m.group(0))
            if closing:
                break
        out.append(
            call(
                "CZI",
                title,
                link,
                pub,
                closing,
                "Check CZI RFA page for exact cycle dates and India/foreign non-profit eligibility",
            )
        )
    return out


BIOHUB_SKIP = re.compile(r"investigator-program-new-york|rare-as-one", re.I)


def fetch_biohub(url):
    index = get(url)
    rfa_urls = []
    for blk in index.split("card-inner-content")[1:]:
        lm = re.search(
            r'<a[^>]+href="(https?://(?:biohub\.org/funding/|chanzuckerberg\.com/rfa/)[^"]+)"',
            blk[:2200],
            re.S | re.I,
        )
        if lm:
            u = lm.group(1)
            if (
                u not in rfa_urls
                and u.rstrip("/") != "https://biohub.org/funding"
                and not BIOHUB_SKIP.search(u)
            ):
                rfa_urls.append(u)

    def fetch_one(u):
        try:
            return u, get(u, timeout=20)
        except Exception:
            return u, ""

    details = {}
    if rfa_urls:
        with concurrent.futures.ThreadPoolExecutor(6) as ex:
            for u, body in ex.map(fetch_one, rfa_urls[:12]):
                details[u] = body
    return json.dumps({"index": index, "details": details})


def parse_biohub(raw):
    if raw.lstrip().startswith("{"):
        env = json.loads(raw)
        page = env.get("index") or ""
        details = env.get("details") or {}
    else:
        page, details = raw, {}
    if "biohub.org/funding" not in page and "Funding opportunities" not in page:
        raise ValueError("Biohub funding page layout changed")
    out = []
    seen = set()
    # Each funding card wraps its own heading, excerpt, and Apply now / Learn more link
    for blk in page.split("card-inner-content")[1:]:
        chunk = blk[:2200]
        hm = re.search(r"<h[2-4][^>]*>(.*?)</h[2-4]>", chunk, re.S | re.I)
        lm = re.search(
            r'<a[^>]+href="(https?://(?:biohub\.org/funding/|chanzuckerberg\.com/rfa/)[^"]+)"[^>]*>(.*?)</a>',
            chunk,
            re.S | re.I,
        )
        if not hm or not lm:
            continue
        title = text(hm.group(1))
        url = lm.group(1)
        cta = text(lm.group(2))
        if (
            not title
            or url in seen
            or url.rstrip("/") == "https://biohub.org/funding"
            or BIOHUB_SKIP.search(url)
        ):
            continue
        seen.add(url)
        desc = text(chunk)
        opening = closing = None
        for dm in DEADLINE.finditer(desc):
            closing = parse_date(dm.group(0))
            if closing:
                break
        det_txt = text(strip_comments(details.get(url) or ""))
        if det_txt:
            om = re.search(
                r"(?:Open\s+Date|Application\s+portal\s+opens)\s*[:\-]?\s*([A-Za-z]+\.?\s+\d{1,2},?\s+20\d\d|\d{1,2}\s+[A-Za-z]+\.?,?\s+20\d\d)",
                det_txt,
                re.I,
            )
            if om:
                opening = parse_date(om.group(1))
            cm = re.search(
                r"(?:Close\s+Date|Applications\s+due(?:\s+by)?|closed)\s*[:\-]?\s*([A-Za-z]+\.?\s+\d{1,2},?\s+20\d\d|\d{1,2}\s+[A-Za-z]+\.?,?\s+20\d\d)",
                det_txt,
                re.I,
            )
            if cm:
                closing = parse_date(cm.group(1)) or closing
        is_open = bool(re.search(r"apply", cta, re.I))
        note = (
            None
            if closing
            else (
                "Open ('Apply now' on Biohub funding page); confirm deadline & eligibility on RFA page"
                if is_open
                else "Listed on Biohub funding page; open RFA page to confirm current cycle status"
            )
        )
        out.append(
            call(
                "BIOHUB",
                title,
                url,
                opening,
                closing,
                note,
                rolling=is_open and closing is None,
            )
        )
    return out


def parse_biswas(page):
    if "Fast Grants" not in page or "Biswas" not in page:
        raise ValueError("Biswas Fast Grants page layout changed")
    plain = text(page)
    # Match "Applications open November 15 - December 15, 2026" or similar cycle dates
    opening = closing = None
    rng = re.search(
        r"Applications\s+open\s+([A-Za-z]+\s+\d{1,2}(?:,?\s+20\d\d)?)\s*[-–to]+\s*([A-Za-z]+\s+\d{1,2},?\s+20\d\d)",
        plain,
        re.I,
    )
    if rng:
        closing = parse_date(rng.group(2))
        yr = closing[:4] if closing else ""
        o_raw = rng.group(1)
        opening = parse_date(o_raw if re.search(r"20\d\d", o_raw) else f"{o_raw} {yr}")
    else:
        for m in DEADLINE.finditer(plain):
            closing = parse_date(m.group(0))
            if closing:
                break
    if not closing and not re.search(r"fast grants", plain, re.I):
        return []
    return [
        call(
            "BISWAS",
            "Biswas Family Foundation Fast Grants Program (AI & Health)",
            SOURCES["BISWAS"]["url"],
            opening,
            closing,
            None
            if closing
            else "Check Biswas Fast Grants page for next application window",
            total_funding="$25K / $50K / $100K (single payment; indirect costs <= 15%)",
            duration="12 months",
            areas=["AI, data & computing", "Health & medicine"],
            stype="Research grant",
        )
    ]


def parse_evindia(page):
    if "Emergent Ventures" not in page:
        raise ValueError("Emergent Ventures application form layout changed")
    plain = text(page)
    if re.search(
        r"form\s+is\s+(?:currently\s+)?closed|applications\s+are\s+(?:currently\s+)?closed|no\s+longer\s+accepting",
        plain,
        re.I,
    ):
        return []
    if not re.search(r"\bIndia\b", plain):
        return []
    return [
        call(
            "EVINDIA",
            "Emergent Ventures India — Fast Grants & Fellowships",
            SOURCES["EVINDIA"]["url"],
            None,
            None,
            "Rolling fast grants (decisions often within ~1 week); select 'India' under Affected Region; <=1,500-word proposal; no AI-written text",
            total_funding="Flexible (small career-changing grants to larger moonshot grants)",
            rolling=True,
            areas=["Open / any discipline", "Entrepreneurship & translation"],
            stype="Research grant",
        )
    ]


WELLCOME_GLOBAL = re.compile(
    r"south asia|low- or middle-income|anywhere|india|global", re.I
)


def _wellcome_detail_deadline(detail_html):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', detail_html, re.S)
    if not m:
        return None
    s = m.group(1)
    best = None
    for tm in re.finditer(
        r'"__typename"\s*:\s*"ParagraphTimelineMilestone".{0,500}?"title"\s*:\s*"([^"]+)"',
        s,
        re.S,
    ):
        blk, t = tm.group(0), tm.group(1)
        if not re.search(r"deadline|close", t, re.I):
            continue
        iso = re.search(r'"time"\s*:\s*"(20\d\d-\d\d-\d\d)', blk)
        if iso:
            best = max(best or "", iso.group(1))
            continue
        lbl = re.search(r'"milestoneDateLabel"\s*:\s*"([^"]+)"', blk)
        if lbl:
            d = parse_date(lbl.group(1))
            if d:
                best = max(best or "", d)
    return best


def fetch_wellcome(url):
    index = get(url)
    details = {}
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', index, re.S)
    if m:
        try:
            nd = json.loads(m.group(1))
            listings = ((nd.get("props") or {}).get("pageProps") or {}).get(
                "initialListings"
            ) or []
        except Exception:
            listings = []
        to_fetch = []
        for item in listings:
            if (item.get("scheme_status") or "").lower() not in (
                "open",
                "upcoming",
                "",
            ):
                continue
            locs = [l.get("name") or "" for l in item.get("location_ref") or []]
            if locs and not any(WELLCOME_GLOBAL.search(l) for l in locs):
                continue
            href = item.get("url") or ""
            add_txt = (item.get("additional_deadline_text") or "").strip()
            if (
                href
                and not item.get("scheme_closes_for_applications")
                and not re.search(r"year-round|rolling", add_txt, re.I)
            ):
                full_u = urllib.parse.urljoin("https://wellcome.org", href)
                if full_u not in to_fetch:
                    to_fetch.append(full_u)
        for full_u in to_fetch[:8]:
            try:
                details[full_u] = get(full_u, timeout=20)
            except Exception:
                details[full_u] = ""
    return json.dumps({"index": index, "details": details})


def parse_wellcome(raw):
    if raw.lstrip().startswith("{"):
        env = json.loads(raw)
        page = env.get("index") or ""
        details = env.get("details") or {}
    else:
        page, details = raw, {}
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        raise ValueError("Wellcome schemes page layout changed: missing __NEXT_DATA__")
    nd = json.loads(m.group(1))
    listings = ((nd.get("props") or {}).get("pageProps") or {}).get("initialListings")
    if not isinstance(listings, list):
        raise ValueError("Wellcome __NEXT_DATA__ schema changed")
    out = []
    for item in listings:
        if (item.get("scheme_status") or "").lower() not in ("open", "upcoming", ""):
            continue
        locs = [l.get("name") or "" for l in item.get("location_ref") or []]
        if locs and not any(WELLCOME_GLOBAL.search(l) for l in locs):
            continue  # skip UK-only schemes
        title = (item.get("title") or "").strip()
        href = item.get("url") or ""
        if not title or not href:
            continue
        full_u = urllib.parse.urljoin("https://wellcome.org", href)
        opening = parse_date(item.get("scheme_opens_for_applications"))
        closing = parse_date(item.get("scheme_closes_for_applications"))
        add_txt = (item.get("additional_deadline_text") or "").strip()
        is_rolling = closing is None and bool(
            re.search(r"year-round|rolling", add_txt, re.I)
        )
        if closing is None and not is_rolling and details.get(full_u):
            closing = _wellcome_detail_deadline(details[full_u])
        note = add_txt or (
            "Listed on Wellcome schemes page; open scheme page to check active round dates"
            if not closing
            else None
        )
        elig = "; ".join(locs) if locs else None
        if elig and "south asia" in elig.lower():
            elig += " (note: check India Alliance routing for India-based leads)"
        funding = text(item.get("level_of_funding") or "")[:180] or None
        dur = text(item.get("duration_of_funding") or "")[:120] or None
        out.append(
            call(
                "WELLCOME",
                title,
                full_u,
                opening,
                closing,
                note,
                eligibility=elig,
                total_funding=funding,
                duration=dur,
                rolling=is_rolling,
            )
        )
    return out


COEFF_KEEP = re.compile(
    r"health|vaccine|biosecurity|pandemic|strep|science|ai|air quality|lead", re.I
)


def parse_coeff(page):
    if "Apply for Funding" not in page and "Coefficient Giving" not in page:
        raise ValueError("Coefficient Giving page layout changed")
    idx = page.find("<main")
    body = page[idx:] if idx > 0 else page
    out = []
    seen = set()
    # Split by <h2> fund sections, then extract <h3> RFPs inside each
    for h2 in re.finditer(
        r"<h2[^>]*>(.*?)</h2>(.*?)(?=<h2[^>]*>|$)", body, re.S | re.I
    ):
        fund = text(h2.group(1))
        sec = h2.group(2)
        if not fund or fund.lower() == "contents":
            continue
        if not COEFF_KEEP.search(fund):
            continue
        h3s = list(
            re.finditer(r"<h3[^>]*>(.*?)</h3>(.*?)(?=<h3[^>]*>|$)", sec, re.S | re.I)
        )
        if not h3s:
            links = re.findall(r'href="(https?://[^"]+)"', sec)
            if links:
                u = links[0]
                if u not in seen:
                    seen.add(u)
                    desc = text(sec)
                    closing = None
                    for dm in DEADLINE.finditer(desc):
                        closing = parse_date(dm.group(0))
                        if closing:
                            break
                    out.append(
                        call(
                            "COEFF",
                            f"{fund}: Open Call",
                            u,
                            None,
                            closing,
                            "Rolling / open RFP on Coefficient Giving"
                            if not closing
                            else None,
                            rolling=closing is None,
                        )
                    )
            continue
        for h3 in h3s:
            sub = text(h3.group(1))
            chunk = h3.group(2)
            if not sub or sub.lower() == "our funding criteria":
                # keep unsolicited Science & Global Health R&D as rolling
                if "science and global health" not in fund.lower():
                    continue
                sub = "Unsolicited Proposals"
            links = [
                u
                for u in re.findall(r'href="(https?://[^"]+)"', chunk)
                if "coefficientgiving.org" in u or "airtable.com" in u
            ]
            url = links[0] if links else SOURCES["COEFF"]["url"]
            key = (fund, sub)
            if key in seen:
                continue
            seen.add(key)
            desc = text(chunk)
            closing = None
            for dm in DEADLINE.finditer(desc):
                closing = parse_date(dm.group(0))
                if closing:
                    break
            out.append(
                call(
                    "COEFF",
                    f"{fund}: {sub}",
                    url,
                    None,
                    closing,
                    "Rolling / open call on Coefficient Giving; confirm deadline on page"
                    if not closing
                    else None,
                    rolling=closing is None,
                )
            )
    return out


# ---------------------------------------------------------------------------
# Global Public Health, Genomics & Multilateral Funders
# ---------------------------------------------------------------------------


def parse_grand_challenges(page):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        raise ValueError("Grand Challenges page layout changed: missing __NEXT_DATA__")
    nd = json.loads(m.group(1))
    listing = (
        ((nd.get("props") or {}).get("pageProps") or {}).get("initialData") or {}
    ).get("listing")
    if not isinstance(listing, dict) or "data" not in listing:
        raise ValueError("Grand Challenges __NEXT_DATA__ schema changed")
    out = []
    for item in listing.get("data") or []:
        if item.get("hidden"):
            continue
        title = (item.get("main_title") or "").strip()
        href = item.get("url") or item.get("apply_link") or ""
        if not title or not href:
            continue
        if href.startswith(("/grant-opportunity/", "https://www.grandchallenges.org/")):
            url = urllib.parse.urljoin("https://www.grandchallenges.org", href)
        else:
            url = SOURCES["GC"]["url"]
        opening = parse_unix_date(item.get("date"))
        closing = parse_unix_date(item.get("date_end"))
        note = "Coming soon" if item.get("coming_soon") else None
        out.append(call("GC", title, url, opening, closing, note))
    return out


def parse_gcc(page):
    if "Grand Challenges Canada" not in page and "grandchallenges.ca" not in page:
        raise ValueError("Grand Challenges Canada page layout changed")
    out = []
    seen = set()
    for blk in page.split('class="wp-block-heading')[1:]:
        chunk = blk[:2200]
        hm = re.search(r"^[^>]*>(.*?)</h[2-4]>", chunk, re.S | re.I)
        lm = re.search(
            r'href="(https://www\.grandchallenges\.ca/(?:funding-opportunity|rfp)[^"]+)"',
            chunk,
        )
        if not hm or not lm:
            continue
        title = text(hm.group(1))
        url = lm.group(1)
        if not title or url in seen:
            continue
        seen.add(url)
        desc = text(chunk[hm.end() : lm.start()])
        if re.search(r"no longer accepting applications", desc, re.I):
            continue
        all_dates = []
        for dm in re.finditer(
            r"[A-Za-z]+\s+\d{1,2},?\s+20\d\d|\d{1,2}\s+[A-Za-z]+\s+20\d\d", desc
        ):
            d = parse_date(dm.group(0))
            if d:
                all_dates.append(d)
        closing = max(all_dates) if all_dates else None
        note = "Extended" if re.search(r"extended", desc, re.I) else None
        out.append(call("GCC", title, url, None, closing, note))
    return out


def parse_cepi(page):
    if "openProposals" not in page and "Calls for Proposals" not in page:
        raise ValueError("CEPI calls page layout changed")
    m = re.search(r"&quot;openProposals&quot;:\[1,(\[\[.*?\]\])\],&quot;", page, re.S)
    if not m:
        return []
    raw_arr = html.unescape(m.group(1))
    out = []
    for title, body_raw in re.findall(
        r'"title":\[0,"([^"]+)"\],"body":\[0,"((?:\\.|[^"\\])*)"\]', raw_arr
    ):
        body = text(body_raw.replace('\\"', '"').replace("\\/", "/"))
        closing = None
        for dm in DEADLINE.finditer(body):
            closing = parse_date(dm.group(0))
            if closing:
                break
        if not closing:
            closing = parse_date(body)
        is_rolling = bool(re.search(r"rolling basis", body, re.I)) and not closing
        note = (
            "Rolling review; confirm cutoff on CEPI portal"
            if re.search(r"rolling basis", body, re.I)
            else None
        )
        out.append(
            call(
                "CEPI",
                html.unescape(title),
                SOURCES["CEPI"]["url"],
                None,
                closing,
                note,
                rolling=is_rolling,
            )
        )
    return out


IDRC_AFRICA_ONLY = re.compile(
    r"\b(?:sub-saharan africa|in africa|african adolescents|advancing africa|sgci)\b",
    re.I,
)


def parse_idrc(page):
    if "views-field-title" not in page and "idrc-crdi.ca" not in page:
        raise ValueError("IDRC funding page layout changed")
    out = []
    seen = set()
    for blk in re.findall(
        r"views-field-title.*?views-field-field-award-deadline.*?</div>", page, re.S
    ):
        hm = re.search(
            r'href="(/en/funding/[a-z0-9-]+)"[^>]*>(.*?)</a>', blk, re.S | re.I
        )
        if not hm:
            continue
        href, title = hm.group(1), text(hm.group(2))
        if not title or href in seen or IDRC_AFRICA_ONLY.search(title):
            continue
        seen.add(href)
        dm = re.search(r"Deadline:\s*([^<]+)", text(blk), re.I)
        closing = parse_date(dm.group(1)) if dm else parse_date(text(blk))
        out.append(
            call(
                "IDRC",
                title,
                urllib.parse.urljoin("https://idrc-crdi.ca", href),
                None,
                closing,
            )
        )
    return out


def parse_icgeb(page):
    if "Open Grant Calls" not in page and "ICGEB" not in page:
        raise ValueError("ICGEB grants page layout changed")
    out = []
    # Open calls section (between "Open Grant Calls" and "Closed calls")
    open_m = re.search(r"Open Grant Calls(.*?)Closed calls", page, re.S | re.I)
    if open_m:
        for href, raw_t in re.findall(
            r'<a[^>]+href="(https://www\.icgeb\.org/grants/[^"]+)"[^>]*>(.*?)</a>',
            open_m.group(1),
            re.S,
        ):
            t = text(raw_t)
            if t:
                out.append(
                    call(
                        "ICGEB",
                        t,
                        href,
                        None,
                        None,
                        "Listed under Open Grant Calls on ICGEB; confirm deadline on call page",
                        rolling=True,
                    )
                )
    # Upcoming calls section (often announces next annual CRP deadline)
    up_m = re.search(
        r"Upcoming calls(.*?)(?:Impact of the CRP|</article>|$)", page, re.S | re.I
    )
    if up_m:
        up_txt = text(up_m.group(1))
        d = parse_date(up_txt)
        if d:
            out.append(
                call(
                    "ICGEB",
                    f"ICGEB Collaborative Research Programme (CRP) Grants ({d[:4]})",
                    SOURCES["ICGEB"]["url"],
                    None,
                    d,
                    "Upcoming annual CRP call announced on ICGEB grants page",
                )
            )
    return out


def parse_embo(page):
    if "Global Investigator Network" not in page:
        raise ValueError("EMBO GIN page layout changed")
    plain = text(page)
    m = re.search(
        r"Application deadline is\s+(\d{1,2})\s+([A-Za-z]+)(?:\s+(20\d\d))?",
        plain,
        re.I,
    )
    if not m:
        return []
    day = int(m.group(1))
    month = MONTHS.get(m.group(2)[:3].lower())
    if not month:
        return []
    if m.group(3):
        closing = datetime.date(int(m.group(3)), month, day).isoformat()
        note = "Confirm time zone (CEST) on EMBO page"
    else:
        closing = next_annual_date(day, month)
        note = f"Annual deadline on page ({day} {m.group(2)}, 14:00 CEST); confirm active cycle on EMBO page"
    return [
        call(
            "EMBO",
            "EMBO Global Investigator Network",
            SOURCES["EMBO"]["url"],
            None,
            closing,
            note,
            duration="4 years",
            areas=["Life sciences & biotech"],
            stype="Fellowship",
        )
    ]


def fetch_fogarty(url):
    page = get(url, timeout=25)
    codes = sorted(
        set(
            re.findall(
                r"https://grants\.nih\.gov/grants/guide/(?:pa|rfa)-files/([A-Z]+-\d{2}-\d{3})\.html",
                page,
                re.I,
            )
        )
    )
    grants_gov = {}

    def lookup(code):
        try:
            res = json.loads(
                post_json(
                    "https://api.grants.gov/v1/api/search2",
                    {"oppNum": code, "rows": 3},
                    timeout=20,
                )
            )
            for h in (res.get("data") or {}).get("oppHits") or []:
                if (h.get("number") or "").upper() == code.upper() and h.get("id"):
                    return (
                        code.upper(),
                        f"https://www.grants.gov/search-results-detail/{h['id']}",
                    )
        except Exception:
            pass
        return code.upper(), None

    if codes:
        with concurrent.futures.ThreadPoolExecutor(6) as ex:
            for code, gg_url in ex.map(lookup, codes):
                if gg_url:
                    grants_gov[code] = gg_url
    return json.dumps({"index": page, "grants_gov": grants_gov})


def parse_fogarty(raw):
    if raw.lstrip().startswith("{"):
        env = json.loads(raw)
        page = env.get("index") or ""
        grants_gov = env.get("grants_gov") or {}
    else:
        page, grants_gov = raw, {}
    if "Fogarty" not in page and "fic.nih.gov" not in page:
        raise ValueError("NIH Fogarty page layout changed")
    out = []
    seen = set()
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        hm = re.search(
            r'href="(https://grants\.nih\.gov/grants/guide/(?:pa|rfa)-files/([^"]+))\.html"[^>]*>(.*?)</a>',
            row,
            re.S | re.I,
        )
        if not hm:
            continue
        nih_url, code, title = (
            hm.group(1) + ".html",
            hm.group(2).upper(),
            text(hm.group(3)),
        )
        if not title or code in seen:
            continue
        seen.add(code)
        # grants.nih.gov answers 403/Cloudflare to automated checks; prefer verified Grants.gov 200 detail page, else Fogarty listing (200)
        url = grants_gov.get(code) or (
            SOURCES["FOGARTY"]["url"] if raw.lstrip().startswith("{") else nih_url
        )
        row_txt = text(row)
        closing = parse_date(row_txt)
        out.append(
            call(
                "FOGARTY",
                title,
                url,
                None,
                closing,
                "Check NIH Guide / Grants.gov notice for foreign/LMIC direct-award eligibility (NOT-OD-25-104)",
            )
        )
    return out


def fetch_horizon(url):
    boundary = "----HorizonSediaBoundary7MA4YWxk"
    query = json.dumps(
        {
            "bool": {
                "must": [
                    {"terms": {"type": ["1", "2"]}},
                    {"terms": {"status": ["31094501", "31094502"]}},
                    {"terms": {"programmePeriod": ["2021 - 2027"]}},
                    {"terms": {"language": ["en"]}},
                ]
            }
        }
    )
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="query"; filename="blob"\r\n'
        f"Content-Type: application/json\r\n\r\n"
        f"{query}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    combined = []
    for text_q, prefix in (
        ("HORIZON-HLTH", "HORIZON-HLTH"),
        ("HORIZON-CL6", "HORIZON-CL6"),
        ("HORIZON-MSCA", "HORIZON-MSCA"),
        ("ERC%20Synergy", "ERC-"),
    ):
        for page in range(1, 10):
            raw = get(
                f"{url}?apiKey=SEDIA&text={text_q}&pageSize=50&pageNumber={page}",
                data=body,
                headers={
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "Accept": "application/json",
                },
            )
            data = json.loads(raw)
            results = data.get("results")
            if not isinstance(results, list):
                raise ValueError(f"EU SEDIA API schema changed for {text_q}")
            before = len(combined)
            for r in results:
                ident = ((r.get("metadata") or {}).get("identifier") or [""])[0]
                # Only ERC Synergy Grants allow 1 PI based outside EU/Associated countries (e.g. India)
                if ident.startswith(prefix) and (prefix != "ERC-" or "-SYG" in ident.upper()):
                    combined.append(r)
            if len(results) < 50 or len(combined) == before:
                break
    return json.dumps({"results": combined})


HORIZON_SKIP = re.compile(r"^HORIZON-MSCA-\d{4}-(?:COFUND|CITIZENS)-", re.I)
HORIZON_SKIP_ACTION = re.compile(r"Cofund|Pre-commercial Procurement", re.I)


def parse_horizon(raw):
    doc = json.loads(raw)
    if "results" not in doc:
        raise ValueError("EU SEDIA API schema changed")
    today = datetime.date.today().isoformat()
    out = []
    seen = set()
    for r in doc["results"]:
        md = r.get("metadata") or {}
        ident = (md.get("identifier") or [""])[0].strip()
        title = (md.get("title") or [""])[0].strip()
        actions = " ".join(md.get("typesOfAction") or ())
        if (
            not ident
            or not title
            or ident in seen
            or HORIZON_SKIP.search(ident)
            or HORIZON_SKIP_ACTION.search(actions)
        ):
            continue
        if ident.startswith("ERC-") and "-SYG" not in ident.upper():
            continue
        seen.add(ident)
        opening = ((md.get("startDate") or [""])[0])[:10] or None
        deadlines = sorted({d[:10] for d in (md.get("deadlineDate") or []) if d})
        future = [d for d in deadlines if d >= today]
        # For two-stage / multi-cutoff calls, show earliest upcoming cutoff so PIs do not miss Stage 1
        closing = future[0] if future else (deadlines[-1] if deadlines else None)
        status_codes = md.get("status") or []
        note = (
            "Forthcoming Horizon Europe topic"
            if "31094501" in status_codes and "31094502" not in status_codes
            else None
        )
        if len(deadlines) > 1:
            note = f"Two-stage / multiple cut-offs ({', '.join(deadlines)})"
        url = f"https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen/opportunities/topic-details/{ident.lower()}"
        is_msca = ident.startswith("HORIZON-MSCA")
        is_cl6 = ident.startswith("HORIZON-CL6")
        is_erc_syg = ident.startswith("ERC-") and "-SYG" in ident.upper()
        default_area = (
            "Open / any discipline"
            if (is_msca or is_erc_syg)
            else ("Agriculture & food" if is_cl6 else "Health & medicine")
        )
        if is_erc_syg:
            elig = "ERC Synergy Grant (2–4 PIs, up to €10M–€14M, 6 yrs): 1 PI may be hosted in India alongside European co-PIs"
        elif is_msca:
            elig = "MSCA mobility/consortium: requires European host or consortium partners (Indian institutions join as associated partners / non-EU beneficiaries)"
        else:
            elig = None
        out.append(
            call(
                "HORIZON",
                f"{title} ({ident})",
                url,
                opening,
                closing,
                note,
                eligibility=elig,
                areas=area(title, default_area),
            )
        )
    return out


# ---------------------------------------------------------------------------
# Open-Source Statistical Software & Industry Research Awards
# ---------------------------------------------------------------------------


def parse_rconsortium(page):
    if "Important Deadlines" not in page and "R Consortium" not in page:
        raise ValueError("R Consortium CFP page layout changed")
    idx = page.find("Important Deadlines")
    sec = text(page[idx : idx + 2500]) if idx >= 0 else text(page)
    out = []
    for m in re.finditer(
        r"((?:First|Second|Third)\s+Grant\s+cycle\s*[-–]\s*20\d\d)(.*?)(?=(?:First|Second|Third)\s+Grant\s+cycle|The Process|$)",
        sec,
        re.S | re.I,
    ):
        cycle, body = m.group(1).strip(), m.group(2)
        om = re.search(
            r"([A-Za-z]+\s+\d{1,2},?\s+20\d\d)\s*[—–-]\s*Grant Application period opens",
            body,
            re.I,
        )
        cm = re.search(
            r"([A-Za-z]+\s+\d{1,2},?\s+20\d\d)\s*[—–-]\s*Grant Application period closes",
            body,
            re.I,
        )
        opening = parse_date(om.group(1)) if om else None
        closing = parse_date(cm.group(1)) if cm else None
        if opening or closing:
            out.append(
                call(
                    "RCONSORTIUM",
                    f"R Consortium ISC Grants — {cycle}",
                    SOURCES["RCONSORTIUM"]["url"],
                    opening,
                    closing,
                    "Closes 11:59pm US ET; open globally for R infrastructure & statistical packages",
                    areas=["AI, data & computing", "Mathematics"],
                )
            )
    return out


def parse_numfocus(page):
    if "Small Development Grants" not in page and "NumFOCUS" not in page:
        raise ValueError("NumFOCUS SDG page layout changed")
    plain = text(page)
    m_yr = re.search(r"(20\d\d)\s+Funding\s+Rounds", plain, re.I)
    if not m_yr:
        return []
    yr = m_yr.group(1)
    sec = plain[m_yr.start() : m_yr.start() + 1400]
    out = []
    for rm in re.finditer(r"(Round\s+\d+)(.*?)(?=Round\s+\d+|$)", sec, re.I):
        rnd, body = rm.group(1).strip(), rm.group(2)
        om = re.search(r"Announcement:\s*([A-Za-z]+\.?\s+\d{1,2})", body, re.I)
        cm = re.search(
            r"Proposal Submission Deadline:\s*([A-Za-z]+\.?\s+\d{1,2})", body, re.I
        )
        opening = parse_date(f"{om.group(1)} {yr}") if om else None
        closing = parse_date(f"{cm.group(1)} {yr}") if cm else None
        if opening or closing:
            out.append(
                call(
                    "NUMFOCUS",
                    f"NumFOCUS Small Development Grants — {yr} {rnd}",
                    SOURCES["NUMFOCUS"]["url"],
                    opening,
                    closing,
                    "For NumFOCUS-sponsored/affiliated open-source scientific software projects",
                    areas=["AI, data & computing"],
                )
            )
    return out


def parse_os4science(raw):
    items = json.loads(raw)
    if not isinstance(items, list):
        raise ValueError("OS4Science WP REST API returned unexpected payload")
    out = []
    date_pat = r"([A-Za-z]+\.?\s+\d{1,2},?\s+20\d\d|\d{1,2}\s+[A-Za-z]+\.?,?\s+20\d\d)"
    for x in items:
        title = text((x.get("title") or {}).get("rendered") or "")
        link = x.get("link") or ""
        if not title or not link:
            continue
        body = text((x.get("content") or {}).get("rendered") or "")
        om = re.search(
            rf"Applications\s+open(?:\s*\(LOI\))?\s*[:\-]?\s*{date_pat}", body, re.I
        )
        opening = (
            parse_date(om.group(1)) if om else ((x.get("date") or "")[:10] or None)
        )
        lm = re.search(
            rf"(?:Letters?\s+of\s+intent|LOI)\s+due\s*[:\-]?\s*{date_pat}", body, re.I
        )
        fm = re.search(
            rf"(?:Full\s+(?:proposals?|applications?)|Applications)\s+due\s*[:\-]?\s*{date_pat}",
            body,
            re.I,
        )
        loi_due = parse_date(lm.group(1)) if lm else None
        full_due = parse_date(fm.group(1)) if fm else None
        closing = loi_due or full_due
        if not closing:
            for dm in DEADLINE.finditer(body):
                closing = parse_date(dm.group(0))
                if closing:
                    break
        note = None
        if loi_due and full_due:
            note = f"LOI due {loi_due}; invited full proposals due {full_due}"
        elif loi_due:
            note = "Letter of intent (LOI) deadline"
        elif not closing:
            note = "Check OS4Science RFA page for current cycle dates"
        amts = []
        for a in re.findall(r"\$[\d,]+(?:\.\d+)?(?:\s*[KMBkmb])?", body[:1200]):
            if a not in amts:
                amts.append(a)
        funding = " / ".join(f"Up to {a}" for a in amts[:2]) if amts else None
        dm_dur = re.search(r"\bover\s+(\d+\s+years?)\b", body[:1200], re.I)
        dur = dm_dur.group(1) if dm_dur else None
        tags = area(title, "AI, data & computing")
        if (
            re.search(r"life\s+science|biolog|biomed|genom", title, re.I)
            and "Life sciences & biotech" not in tags
        ):
            tags = (tags + ["Life sciences & biotech"])[:3]
        out.append(
            call(
                "OS4SCIENCE",
                f"OS4Science — {title}"
                if "os4science" not in title.lower()
                and "open source for science" not in title.lower()
                else title,
                link,
                opening,
                closing,
                note,
                total_funding=funding,
                duration=dur,
                areas=tags,
                stype="RFP / EoI (commissioned work)" if loi_due else "Research grant",
            )
        )
    return out


def parse_catalyst(page):
    low = page.lower()
    if "catalyst" not in low or (
        "research software" not in low and "tracks" not in low
    ):
        raise ValueError("Research Software Catalyst Fund page layout changed")
    out = []
    for blk in re.split(r'<div\s+class="track(?:\s+[^"]*)?"[^>]*>', page, flags=re.I)[
        1:
    ]:
        end = blk.find("</dl>")
        chunk = blk[: end + 5] if end > 0 else blk[:1500]
        hm = re.search(r"<h[2-4][^>]*>(.*?)</h[2-4]>", chunk, re.S | re.I)
        if not hm:
            continue
        title = text(hm.group(1))
        if not title:
            continue
        bm = re.search(r'class="[^"]*badge[^"]*"[^>]*>(.*?)</span>', chunk, re.S | re.I)
        badge = text(bm.group(1)) if bm else ""
        facts = {}
        for fm in re.finditer(
            r"<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>", chunk, re.S | re.I
        ):
            facts[text(fm.group(1)).lower()] = text(fm.group(2))
        closing = parse_date(facts.get("deadline") or "")
        is_closed = bool(re.search(r"\bclosed\b", badge, re.I))
        is_planned = bool(re.search(r"\bplanned\b|\bupcoming\b", badge, re.I))
        is_open = bool(re.search(r"\bopen\b", badge, re.I))
        if is_closed and not closing:
            continue
        if is_planned:
            opens = facts.get("opens") or "TBA"
            note = f"Planned (opens {opens}); monitor page for RFA launch"
        elif is_open:
            note = "Open worldwide; up to 10% indirects allowed (universities, informal teams, or individuals)"
        else:
            note = f"Status: {badge}" if badge else None
        out.append(
            call(
                "CATALYST",
                f"Research Software in the Age of AI — {title}",
                SOURCES["CATALYST"]["url"],
                None,
                closing,
                note,
                total_funding=facts.get("award"),
                duration=facts.get("duration"),
                rolling=is_open and closing is None,
                areas=["AI, data & computing"],
                stype="Research grant",
            )
        )
    return out


CURIOSS_GLOBAL = re.compile(
    r"\b(?:global|worldwide|international|india|anywhere)\b", re.I
)
CURIOSS_SKIP_HOSTS = {
    "researchsoftwarecatalyst.fund",
    "os4science.org",
    "nlnet.nl",
    "r-consortium.org",
    "numfocus.org",
    "sovereign.tech",
    "floss.fund",
    "fossunited.org",
    "chanzuckerberg.com",
    "biohub.org",
    "wellcome.org",
    "wellcomeleap.org",
    "sloan.org",
    "simonsfoundation.org",
    "amazon.science",
    "research.google",
}


def parse_curioss(page):
    if "funding-card" not in page and "Funding Opportunities" not in page:
        raise ValueError("CURIOSS funding-opportunities page layout changed")
    out = []
    seen = set()
    for m in re.finditer(
        r"<article\b([^>]*funding-card[^>]*)>(.*?)</article>", page, re.S | re.I
    ):
        attrs, body = m.group(1), m.group(2)
        gm = re.search(
            r"<dt[^>]*>\s*Geography\s*</dt>\s*<dd[^>]*>(.*?)</dd>", body, re.S | re.I
        )
        geo = text(gm.group(1)) if gm else ""
        if not CURIOSS_GLOBAL.search(geo):
            continue
        wm = re.search(
            r'<dt[^>]*>\s*Website\s*</dt>\s*<dd[^>]*>.*?href="([^"]+)"',
            body,
            re.S | re.I,
        )
        hm = re.search(r"<h3[^>]*>(.*?)</h3>", body, re.S | re.I)
        if not hm:
            continue
        url = wm.group(1).strip() if wm else ""
        if not url:
            hl = re.search(r'href="([^"]+)"', hm.group(1), re.I)
            url = hl.group(1).strip() if hl else SOURCES["CURIOSS"]["url"]
        host = (urllib.parse.urlsplit(url).hostname or "").lower().removeprefix("www.")
        if host in CURIOSS_SKIP_HOSTS:
            continue
        title = text(hm.group(1))
        if not title or url in seen:
            continue
        seen.add(url)
        fm = re.search(r'data-funder="([^"]+)"', attrs, re.I)
        funder = html.unescape(fm.group(1)).strip() if fm else ""
        if funder and funder.split("(")[0].strip().lower() not in title.lower():
            title = f"{title} ({funder.split('(')[0].strip()})"
        dm_sort = re.search(r'data-deadline-sort="([^"]+)"', attrs, re.I)
        dl_m = re.search(
            r"<strong>\s*Deadline:\s*</strong>(.*?)</p>", body, re.S | re.I
        )
        dl_txt = text(dl_m.group(1)) if dl_m else ""
        closing = parse_date(dm_sort.group(1)) if dm_sort else None
        if not closing and dl_txt:
            closing = parse_date(dl_txt)
        is_rolling = bool(re.search(r"\brolling\b", dl_txt, re.I)) and closing is None

        def _clip(s, n):
            if len(s) <= n:
                return s
            return s[:n].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"

        am = re.search(
            r'<div class="mb-3">\s*<p><strong>(.*?)</strong></p>', body, re.S | re.I
        )
        funding = _clip(text(am.group(1)), 140) if am else None
        em = re.search(
            r"<dt[^>]*>\s*Eligibility\s*</dt>\s*<dd[^>]*>(.*?)</dd>", body, re.S | re.I
        )
        elig_txt = text(em.group(1)) if em else ""
        elig = f"{geo} — {_clip(elig_txt, 180)}" if elig_txt else geo
        bm = re.search(r'class="[^"]*badge[^"]*"[^>]*>(.*?)</span>', body, re.S | re.I)
        badge = text(bm.group(1)) if bm else ""
        stype = "Fellowship" if "fellow" in badge.lower() else None
        out.append(
            call(
                "CURIOSS",
                title,
                url,
                None,
                closing,
                _clip(dl_txt, 160) if dl_txt and not closing else None,
                eligibility=elig,
                total_funding=funding,
                rolling=is_rolling,
                areas=area(title, "AI, data & computing"),
                stype=stype,
            )
        )
    return out


def parse_flossfund(page):
    if "FLOSS" not in page or (
        "dir.floss.fund" not in page and "funding.json" not in page.lower()
    ):
        raise ValueError("FLOSS/fund homepage layout changed")
    plain = text(page)
    if re.search(
        r"applications\s+are\s+(?:currently\s+)?closed|fund\s+is\s+(?:currently\s+)?paused",
        plain,
        re.I,
    ):
        return []
    return [
        call(
            "FLOSSFUND",
            "FLOSS/fund — Annual Free & Open Source Software Grants",
            SOURCES["FLOSSFUND"]["url"],
            None,
            None,
            "Rolling submissions via funding.json manifest at dir.floss.fund/submit (India-based Zerodha fund; no FCRA needed)",
            total_funding="$10,000–$100,000/yr ($1M/yr total pool)",
            rolling=True,
            areas=["AI, data & computing"],
            stype="Research grant",
        )
    ]


def parse_fossunited(page):
    if "FOSS United" not in page or (
        "Project Grants" not in page and "/grants/projects" not in page
    ):
        raise ValueError("FOSS United grants page layout changed")
    plain = text(page)
    if re.search(
        r"grants\s+program\s+is\s+(?:currently\s+)?closed|applications\s+paused",
        plain,
        re.I,
    ):
        return []
    out = []
    if "/grants/projects" in page or "Project Grants" in page:
        out.append(
            call(
                "FOSSUNITED",
                "FOSS United Project Grants",
                "https://fossunited.org/grants/projects",
                None,
                None,
                "Rolling applications for Indian FOSS software & scientific computing projects (INR grants)",
                rolling=True,
                areas=["AI, data & computing"],
                stype="Research grant",
            )
        )
    if "/grants/fellowships" in page or "Fellowships" in page:
        out.append(
            call(
                "FOSSUNITED",
                "FOSS United Fellowships",
                "https://fossunited.org/grants/fellowships",
                None,
                None,
                "Rolling stipends for Indian developers/students contributing to FOSS (incl. scientific Python)",
                rolling=True,
                areas=["AI, data & computing"],
                stype="Fellowship",
            )
        )
    return out


def parse_sovereigntech(page):
    if "Sovereign Tech Fund" not in page:
        raise ValueError("Sovereign Tech Fund page layout changed")
    plain = text(page)
    if re.search(
        r"not\s+(?:currently\s+)?accepting\s+applications|applications\s+are\s+(?:currently\s+)?closed|applications\s+(?:are\s+)?paused",
        plain,
        re.I,
    ):
        return []
    if "Application Platform" not in plain and "apply.sovereign.tech" not in page:
        return []
    mm = re.search(r"exceed\s*(€[\d,]+)", plain, re.I)
    funding = (
        f">{mm.group(1)} (minimum project size)"
        if mm
        else ">€50,000 (minimum project size)"
    )
    return [
        call(
            "SOVEREIGNTECH",
            "Sovereign Tech Fund — Open Digital Base Infrastructure Grants",
            SOURCES["SOVEREIGNTECH"]["url"],
            None,
            None,
            "Ongoing submissions via apply.sovereign.tech (up to 10-week review); no hard deadline",
            total_funding=funding,
            rolling=True,
            areas=["AI, data & computing"],
            stype="Research grant",
        )
    ]


def parse_nlnet(page):
    if "NLnet" not in page or (
        "Select a fund" not in page and "Next deadline" not in page
    ):
        raise ValueError("NLnet propose page layout changed")
    plain = text(re.sub(r"</?sup[^>]*>", "", page, flags=re.I))
    dm = re.search(
        r"Next\s+deadline\s*:?\s*([A-Za-z]+\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+20\d\d|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\.?,?\s+20\d\d)",
        plain,
        re.I,
    )
    closing = parse_date(dm.group(1)) if dm else None
    funds = []
    sm = re.search(r'<select[^>]*name="call"[^>]*>(.*?)</select>', page, re.S | re.I)
    if sm:
        for om in re.finditer(
            r'<option[^>]*value="([^"]+)"[^>]*>(.*?)</option>', sm.group(1), re.S | re.I
        ):
            lbl = text(om.group(2))
            if om.group(1).strip() and lbl and not lbl.startswith("--"):
                funds.append(lbl)
    fund_str = f"Active funds: {', '.join(funds)}; " if funds else ""
    note = f"{fund_str}12:00 CET bi-monthly cutoffs; EU dimension required for Horizon-funded streams"
    if not closing and not funds:
        return []
    return [
        call(
            "NLNET",
            "NLnet Foundation Open Calls",
            SOURCES["NLNET"]["url"],
            None,
            closing,
            note,
            total_funding="€5,000–€50,000 (initial grant; scale-up possible)",
            rolling=closing is None,
            areas=["AI, data & computing"],
            stype="Research grant",
        )
    ]


def parse_amazon_rss(raw):
    root = ET.fromstring(raw)
    items = root.findall(".//item")
    if not items and root.find(".//channel") is None:
        raise ValueError("Amazon Research Awards RSS schema changed")
    out = []
    for it in items:
        title = text(it.findtext("title") or "")
        link = (it.findtext("link") or "").strip()
        desc = text(it.findtext("description") or "")
        pub = parse_rfc2822_date(it.findtext("pubDate"))
        if not title or not link:
            continue
        closing = None
        for m in DEADLINE.finditer(desc):
            closing = parse_date(m.group(0))
            if closing:
                break
        out.append(
            call(
                "AMAZON",
                title,
                link,
                pub,
                closing,
                "Check Amazon Research Awards CFP page for exact submission deadline"
                if not closing
                else None,
            )
        )
    return out


def parse_google_ara(page):
    if (
        "Google Academic Research Awards" not in page
        and "google-academic-research-awards" not in page
    ):
        raise ValueError("Google ARA page layout changed")
    m_hdr = re.search(r"(20\d\d)\s+global requests for proposals", page, re.I)
    yr = m_hdr.group(1) if m_hdr else str(datetime.date.today().year)
    out = []
    seen = set()
    for m in re.finditer(
        r'<a[^>]+class="[^"]*glue-card[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
        page,
        re.S | re.I,
    ):
        href, body = m.group(1), m.group(2)
        if "/programs-and-events/" not in href:
            continue
        tm = re.search(r'class="headline-\d[^"]*"[^>]*>(.*?)</span>', body, re.S | re.I)
        if not tm:
            continue
        title = text(tm.group(1))
        if not title or title in seen:
            continue
        seen.add(title)
        url = urllib.parse.urljoin("https://research.google", href)
        desc = text(body)
        closing = None
        for dm in DEADLINE.finditer(desc):
            closing = parse_date(dm.group(0))
            if closing:
                break
        out.append(
            call(
                "GOOGLE",
                f"Google ARA {yr}: {title}",
                url,
                None,
                closing,
                "Open Google ARA RFP page for exact deadline & scope"
                if not closing
                else None,
            )
        )
    return out


def parse_sloan(page):
    if "Sloan Foundation" not in page and "Open Calls" not in page:
        raise ValueError("Sloan open-calls page layout changed")
    idx = page.find("<main")
    end = page.find("</main>", idx) if idx > 0 else -1
    body = strip_comments(
        page[idx:end] if idx > 0 and end > idx else (page[idx:] if idx > 0 else page)
    )
    plain = text(body)
    if re.search(r"does not currently have any open calls", plain, re.I):
        return []
    # Restrict link scanning to the content after the "Open Calls" heading
    oc = re.search(r"Open\s+Calls", body, re.I)
    if oc:
        body = body[oc.end() :]
    out = []
    seen = set()
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', body, re.S | re.I):
        href, raw = m.group(1), m.group(2)
        title = text(raw)
        if not title or len(title) < 12 or title in seen:
            continue
        if not re.search(
            r"call for|open call|\brfp\b|letter of inquiry|request for proposal|proposal|fellowship",
            title,
            re.I,
        ):
            continue
        if re.search(
            r"grant application process|grantees|grants database|open calls$|how to apply",
            title,
            re.I,
        ):
            continue
        seen.add(title)
        url = urllib.parse.urljoin("https://sloan.org", href)
        after_txt = text(body[m.end() : m.end() + 260])
        closing = None
        for dm in DEADLINE.finditer(after_txt):
            closing = parse_date(dm.group(0))
            if closing:
                break
        out.append(call("SLOAN", title, url, None, closing))
    return out


def fetch_cefipra(url):
    pages = {}
    for code, suffix in [("CSRP", "PgmAA.aspx?p=CS"), ("IARDP", "PgmIA.aspx?p=IR")]:
        pages[code] = get(urllib.parse.urljoin(url, suffix))
    return json.dumps(pages)


def parse_cefipra(raw):
    pages = json.loads(raw)
    if not isinstance(pages, dict) or not pages:
        raise ValueError("CEFIPRA payload invalid")
    today = datetime.date.today().isoformat()
    out = []
    for code, page in pages.items():
        if "CEFIPRA" not in page and "cefipra" not in page.lower():
            raise ValueError(f"CEFIPRA {code} page layout changed")
        plain = text(page)
        closing = None
        for m in DEADLINE.finditer(plain):
            d = parse_date(m.group(0))
            if d:
                closing = d
                break
        is_closed = bool(
            re.search(
                r"Current Call for Proposals\s*[-–:]\s*CLOSED|Call for Proposal Closed|Current Call\s*\(Closed\)",
                plain,
                re.I,
            )
        )
        is_open = bool(re.search(r"Call for Proposal\s*\(?Open\)?", plain, re.I))
        if is_closed and not is_open and not (closing and closing >= today):
            continue
        if (closing and closing >= today) or is_open:
            suffix = "PgmAA.aspx?p=CS" if code == "CSRP" else "PgmIA.aspx?p=IR"
            yr_tag = f" ({closing[:4]})" if closing else ""
            out.append(
                call(
                    "CEFIPRA",
                    f"CEFIPRA {code} Call for Proposals{yr_tag}",
                    urllib.parse.urljoin("https://www.cefipra.org/", suffix),
                    None,
                    closing,
                    "Confirm thematic/general areas on CEFIPRA page"
                    if not closing
                    else None,
                )
            )
    return out


NIH_QUERIES = (
    "bioinformatics",
    "biostatistics",
    "computational biology",
    "single cell",
    "public health informatics",
    "global health",
    "statistical methods",
    "biomedical data science",
)


def fetch_nih(url):
    def run_query(kw):
        res = json.loads(
            post_json(
                url,
                {
                    "rows": 25,
                    "oppStatuses": "posted|forecasted",
                    "agencies": "HHS-NIH11",
                    "keyword": kw,
                },
                timeout=25,
            )
        )
        return (res.get("data") or {}).get("oppHits") or []

    hits_by_id = {}
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        for batch in ex.map(run_query, NIH_QUERIES):
            for h in batch:
                oid = str(h.get("id") or "")
                if oid and oid not in hits_by_id:
                    hits_by_id[oid] = h

    def enrich(h):
        try:
            det = json.loads(
                post_json(
                    "https://api.grants.gov/v1/api/fetchOpportunity",
                    {"opportunityId": int(h["id"])},
                    timeout=25,
                )
            )
            desc = text(
                ((det.get("data") or {}).get("synopsis") or {}).get(
                    "applicantEligibilityDesc"
                )
                or ""
            )
            return {**h, "_elig_desc": desc}, True
        except Exception:
            return {**h, "_elig_desc": ""}, False

    with concurrent.futures.ThreadPoolExecutor(12) as ex:
        results = list(ex.map(enrich, hits_by_id.values()))
    failed = sum(1 for _, ok in results if not ok)
    if hits_by_id and failed * 2 >= len(hits_by_id):
        raise RuntimeError(
            f"Grants.gov fetchOpportunity failed for {failed}/{len(hits_by_id)} NIH hits"
        )
    return json.dumps({"oppHits": [row for row, _ in results]})


def parse_nih(raw):
    doc = json.loads(raw)
    if "oppHits" not in doc:
        raise ValueError("Grants.gov NIH API schema changed")
    out = []
    seen = set()
    for h in doc["oppHits"]:
        desc = h.get("_elig_desc") or ""
        # Require explicit direct foreign-organization eligibility (NOT-OD-25-104 restricts subawards)
        if not re.search(
            r"Foreign Organizations?\)\s*are\s+eligible\s+to\s+apply", desc, re.I
        ):
            continue
        num = (h.get("number") or "").strip()
        title = text(h.get("title") or "")
        opp_id = h.get("id")
        if not title or not opp_id or (num or str(opp_id)) in seen:
            continue
        seen.add(num or str(opp_id))
        opening = parse_mdy_date(h.get("openDate"))
        closing = parse_mdy_date(h.get("closeDate"))
        is_forecast = (h.get("oppStatus") or "").lower() == "forecasted"
        is_ongoing_pa = bool(re.match(r"^(?:PAR|PA)-", num, re.I))
        if is_forecast:
            note = "Forecasted NIH NOFO (estimated dates; verify on Grants.gov / NIH Guide)"
        elif is_ongoing_pa:
            note = "Ongoing NIH PAR/PA — standard receipt cycles until expiration date shown; check NIH Guide for next cycle"
        else:
            note = "Check NIH Guide notice for specific receipt dates (closeDate is closing/expiration date)"
        url = f"https://www.grants.gov/search-results-detail/{opp_id}"
        out.append(
            call(
                "NIH",
                f"{title} ({num})" if num else title,
                url,
                opening,
                closing,
                note,
                eligibility="Direct foreign (non-US) organizations eligible to apply (verify NIH Guide & NOT-OD-25-104)",
            )
        )
    return out


HFSP_URLS = {
    "research_grants": "https://www.hfsp.org/funding/hfsp-funding/research-grants",
    "accelerator": "https://www.hfsp.org/accelerator-grant",
    "fellowships": "https://www.hfsp.org/funding/hfsp-funding/postdoctoral-fellowships",
}


def fetch_pages(urls):
    """Any failed page fails the source."""
    with concurrent.futures.ThreadPoolExecutor(max(len(urls), 1)) as ex:
        return dict(zip(urls, ex.map(lambda u: get(u, timeout=25), urls.values())))


def fetch_details(urls, workers=4, timeout=25):
    """A failed detail page maps to "" and the source continues."""

    def one(u):
        try:
            return u, get(u, timeout=timeout)
        except Exception:
            return u, ""

    with concurrent.futures.ThreadPoolExecutor(workers) as ex:
        return dict(ex.map(one, urls))


def fetch_hfsp(url):
    return json.dumps(fetch_pages(HFSP_URLS))


def _first_labeled_date(plain, label_pat, window=70):
    pat = rf"(?:{label_pat}){_NOT_SENT}{{0,{window}}}"
    for m in re.finditer(pat, plain, re.I):
        d = parse_date(m.group(0))
        if d:
            return d
    return None


def parse_hfsp(raw):
    pages = json.loads(raw)
    if not isinstance(pages, dict) or not pages:
        raise ValueError("HFSP payload invalid")
    out = []

    rg = pages.get("research_grants") or ""
    if rg:
        if "Human Frontier Science Program" not in rg and "Research Grants" not in rg:
            raise ValueError("HFSP Research Grants page layout changed")
        p = text(rg)
        init_d = _first_labeled_date(p, r"Initiate a Letter of Intent")
        sub_d = _first_labeled_date(p, r"Submit a Letter of Intent")
        closing = init_d or sub_d
        cyc_m = re.search(
            r"decided in [A-Za-z]+\s+(20\d\d)|(20\d\d)\s+Award Cycle", p, re.I
        )
        cyc = (
            (cyc_m.group(1) or cyc_m.group(2))
            if cyc_m
            else (str(int(closing[:4]) + 1) if closing else "")
        )
        if closing:
            note = (
                f"Mandatory LOI initiation deadline {init_d} (9:00 AM US ET); LOI submission deadline {sub_d}; 2–4 member international teams"
                if init_d and sub_d and init_d != sub_d
                else "Confirm LOI initiation & submission cutoffs (9:00 AM US ET) on HFSP page"
            )
            out.append(
                call(
                    "HFSP",
                    f"HFSP Research Grants — Program & Early Career ({cyc} Award Cycle)"
                    if cyc
                    else "HFSP Research Grants — Program & Early Career",
                    HFSP_URLS["research_grants"],
                    None,
                    closing,
                    note,
                    duration="3 years",
                    eligibility="India is a full HFSP member country (via DBT); 2–4 member international interdisciplinary teams (PI can lead from India; no preliminary data required)",
                    areas=["Life sciences & biotech"],
                    stype="Research grant",
                )
            )

    acc = pages.get("accelerator") or ""
    if acc:
        if "Accelerator Grant" not in acc:
            raise ValueError("HFSP Accelerator Grant page layout changed")
        p = text(acc)
        closing = _first_labeled_date(p, r"Submission deadline|deadline for submitting")
        cyc_m = re.search(r"Accelerator Grants?\s+(20\d\d)", p, re.I)
        cyc = cyc_m.group(1) if cyc_m else (closing[:4] if closing else "")
        if closing:
            out.append(
                call(
                    "HFSP",
                    f"HFSP Accelerator Grants ({cyc} Cycle — India Target Country)",
                    HFSP_URLS["accelerator"],
                    None,
                    closing,
                    "Invite-only add-on submitted by an already-awarded HFSP Research Grant team PI to add a member in India",
                    eligibility="Submitted by awarded HFSP Research Grant team PI (cannot apply independently from India); India is 1 of 7 target countries",
                    areas=["Life sciences & biotech"],
                    stype="Research grant",
                )
            )

    pf = pages.get("fellowships") or ""
    if pf:
        if "Postdoctoral Fellowships" not in pf:
            raise ValueError("HFSP Postdoctoral Fellowships page layout changed")
        p = text(pf)
        init_d = _first_labeled_date(p, r"Letter of Intent Initiation Deadline")
        sub_d = _first_labeled_date(p, r"Letter of Intent Submission Deadline")
        closing = init_d or sub_d
        cyc_m = re.search(r"(20\d\d)\s+Award Cycle", p, re.I)
        cyc = (
            cyc_m.group(1) if cyc_m else (str(int(closing[:4]) + 1) if closing else "")
        )
        if closing:
            note = (
                f"Mandatory LOI initiation deadline {init_d} (9:00 AM US ET); LOI submission deadline {sub_d}; Cross-Disciplinary track targets math/stats/CS PhDs entering life sciences"
                if init_d and sub_d and init_d != sub_d
                else "Confirm LOI initiation & submission cutoffs on HFSP page"
            )
            out.append(
                call(
                    "HFSP",
                    f"HFSP Postdoctoral Fellowships — Long-Term & Cross-Disciplinary ({cyc} Award Cycle)"
                    if cyc
                    else "HFSP Postdoctoral Fellowships — Long-Term & Cross-Disciplinary",
                    HFSP_URLS["fellowships"],
                    None,
                    closing,
                    note,
                    duration="3 years",
                    eligibility="India is a full HFSP member country: Indian PhDs eligible worldwide; international postdocs can be hosted in India",
                    areas=["Life sciences & biotech"],
                    stype="Fellowship",
                )
            )

    if not out:
        raise ValueError("HFSP parsed 0 deadlines: page wording probably changed")
    return out


def fetch_wellcomeleap(url):
    pages = json.loads(get(url, timeout=25))
    if not isinstance(pages, list):
        raise ValueError("Wellcome Leap WP pages API schema changed")
    min_mod = (datetime.date.today() - datetime.timedelta(days=540)).isoformat()
    progs = [
        p
        for p in pages
        if re.match(r"^https://wellcomeleap\.org/programs/[^/]+/$", p.get("link") or "")
        and (p.get("modified") or "")[:10] >= min_mod
    ]
    if not progs:
        raise ValueError("Wellcome Leap WP API returned 0 recent /programs/ pages")
    progs.sort(key=lambda x: x.get("modified") or "", reverse=True)
    progs = progs[:20]

    def one(p):
        try:
            return {
                "title": text((p.get("title") or {}).get("rendered") or ""),
                "link": p["link"],
                "html": get(p["link"], timeout=20),
            }, True
        except Exception:
            return {"title": "", "link": p["link"], "html": ""}, False

    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        results = list(ex.map(one, progs))
    failed = sum(1 for _, ok in results if not ok)
    if progs and failed * 2 >= len(progs):
        raise RuntimeError(
            f"Wellcome Leap detail fetch failed for {failed}/{len(progs)} programs"
        )
    return json.dumps({"programs": [r for r, ok in results if ok]})


def parse_wellcomeleap(raw):
    doc = json.loads(raw)
    if "programs" not in doc:
        raise ValueError("Wellcome Leap payload invalid")
    out = []
    seen = set()
    for p in doc["programs"]:
        title = (p.get("title") or "").strip()
        url = p.get("link") or ""
        plain = text(p.get("html") or "")
        if not title or not url or url in seen or not plain:
            continue
        closing = None
        for label in (
            r"PORTAL\s+ACCEPTING\s+SUBMISSIONS\s+UNTIL",
            r"Day\s+1\s+Submission\s+deadline",
            r"Abstract(?:(?!\.\s).){0,40}Deadline",
        ):
            closing = _first_labeled_date(plain, label, window=65)
            if closing:
                break
        if not closing:
            continue
        seen.add(url)
        fm = re.search(r"\$\d+[MB]\s+PROGRAM", plain, re.I)
        funding = (
            fm.group(0).upper().replace(" PROGRAM", " program budget") if fm else None
        )
        is_selected = bool(
            re.search(r"pleased to announce the selected performers", plain, re.I)
        )
        note = (
            "Abstract submission deadline (11:59 PM US ET); selected performers already announced"
            if is_selected
            else "Abstract submission deadline (11:59 PM US ET); confirm full-proposal timeline on Wellcome Leap page"
        )
        out.append(
            call(
                "WELLCOMELEAP",
                f"Wellcome Leap: {title}",
                url,
                None,
                closing,
                note,
                total_funding=funding,
            )
        )
    return out


SIMONS_US_ONLY = re.compile(
    r"institution in the united states|institutions in the united states|on a campus in the united states|"
    r"only be issued to u\.s\.|u\.s\.\s+nonprofit research universities|u\.s\.\s+institutions?\s+only|"
    r"u\.s\.-based\s+institution|must be (?:employed )?at a u\.s\.|at a u\.s\. (?:university|institution)|"
    r"outside (?:of )?the united states (?:are|is) not eligible|non-u\.s\.\s+institutions (?:are|is) not eligible|"
    r"member institutions of the empire|living in the united states|u\.s\.\s+or\s+canadian|united states or canada|"
    r"phd program in the united states|doctoral program in the united states|degree-granting institution in the united states|"
    r"faculty position at a u\.s\.",
    re.I,
)
SIMONS_INTL_OK = re.compile(
    r"non-u\.s\.\s+institutions(?!\s+(?:are|is)\s+not\b)|domestic and foreign|u\.s\.\s+and\s+foreign|"
    r"within or outside (?:of )?the united states|both in and outside (?:of )?the united states|"
    r"foreign public and private|public and private institutions,\s+such as colleges",
    re.I,
)
SIMONS_SKIP_TITLE = re.compile(r"conference support for rare", re.I)


def fetch_simons(url):
    index = get(url, timeout=25)
    if "Simons Foundation" not in index:
        raise ValueError("Simons funding page layout changed")
    links = sorted(
        {
            m.group(1)
            for m in re.finditer(
                r'href="(https://www\.simonsfoundation\.org/funding/[^"]+)"',
                index,
                re.I,
            )
        }
    )
    if not links and not re.search(r"no (?:open )?funding opportunities", index, re.I):
        raise ValueError("Simons open funding page returned 0 /funding/ links")

    def one(u):
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return {
                    "url": r.geturl(),
                    "html": r.read().decode("utf-8", "replace"),
                }, True
        except Exception:
            return {"url": u, "html": ""}, False

    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        results = list(ex.map(one, links[:40]))
    failed = sum(1 for _, ok in results if not ok)
    if links and failed * 2 >= len(results):
        raise RuntimeError(
            f"Simons detail fetch failed for {failed}/{len(results)} calls"
        )
    dedup = {}
    for r, ok in results:
        if ok and r["url"] not in dedup:
            dedup[r["url"]] = r
    return json.dumps({"calls": list(dedup.values())})


def parse_simons(raw):
    doc = json.loads(raw)
    if "calls" not in doc:
        raise ValueError("Simons payload invalid")
    today = datetime.date.today().isoformat()
    out = []
    for item in doc["calls"]:
        url = item.get("url") or ""
        h = item.get("html") or ""
        if not url or not h:
            continue
        hm = re.search(r"<h1[^>]*>(.*?)</h1>", h, re.S | re.I)
        title = text(hm.group(1)) if hm else ""
        if not title or SIMONS_SKIP_TITLE.search(title):
            continue
        # Extract full Eligibility section (up to next section/main boundary, not a raw-HTML char cap)
        em = re.search(
            r'id=["\']eligibility["\'][^>]*>(.*?)(?:<section\b|</main>|$)',
            h,
            re.S | re.I,
        )
        if not em:
            continue  # require explicit Eligibility section to verify non-US/India eligibility
        elig_txt = text(em.group(1))
        if SIMONS_US_ONLY.search(elig_txt) or not SIMONS_INTL_OK.search(elig_txt):
            continue
        plain = text(h)
        closing = None
        cm = re.search(
            r"Coming Up(.{0,220}?)(?:\bProgram Area\b|\bApply Now\b|\bType\b|$)",
            plain,
            re.I,
        )
        if (
            cm
            and re.search(r"deadline|due|submission", cm.group(1), re.I)
            and not re.search(
                r"notification|funding start|invitation", cm.group(1), re.I
            )
        ):
            closing = parse_date(cm.group(1))
        if not closing:
            stage_dates = []
            for fm in re.finditer(
                rf"(?:LOI|Vision Statement|Full Proposal|Application Submission)\s+Deadline{_NOT_SENT}{{0,55}}",
                plain,
                re.I,
            ):
                d = parse_date(fm.group(0))
                if d:
                    stage_dates.append(d)
            if stage_dates:
                stage_dates = sorted(set(stage_dates))
                future = [d for d in stage_dates if d >= today]
                # Prefer earliest upcoming stage (e.g. mandatory LOI) over later Full Proposal
                closing = future[0] if future else stage_dates[-1]
        is_rolling = closing is None and bool(
            re.search(
                r"Open\s*[—–-]\s*Rolling|deadline is rolling|accepted on a rolling basis",
                plain,
                re.I,
            )
        )
        if not closing and not is_rolling:
            continue
        bm = re.search(r"Budget\s+(\$[\d,.]+(?:\s*(?:USD|M|million))?)", plain, re.I)
        funding = bm.group(1) if bm else None
        note = (
            "Rolling LOI open on Simons Award Manager (SAM)"
            if is_rolling
            else "Confirm LOI/proposal cutoff (US ET) & non-US institutional eligibility on Simons page"
        )
        out.append(
            call(
                "SIMONS",
                title,
                url,
                None,
                closing,
                note,
                total_funding=funding,
                rolling=is_rolling,
            )
        )
    return out


IGSTC_BASE = "https://www.igstc.org/home/"
IGSTC_PAGES = {
    "workshop": ("IGSTC Indo-German Bilateral Workshops", "open_call", None),
    "projects": (
        "IGSTC 2+2 Projects (Research + Industry)",
        "projects_call_text",
        r"Deadline for submitting First Stage Proposals|no later than",
    ),
    "pecfar": (
        "IGSTC PECFAR Paired Early Career Fellowship in Applied Research",
        "pecfar_current_call",
        r"deadline|last date|no later than",
    ),
    "wiser": (
        "IGSTC WISER Women Involvement in Science and Engineering Research",
        "wiser_current_call",
        r"deadline|last date|no later than",
    ),
    "sing": ("IGSTC SING Small Industry Networking Grant", "sing", None),
}


def fetch_igstc(url):
    def one(k):
        return k, get(IGSTC_BASE + IGSTC_PAGES[k][1], timeout=25)

    with concurrent.futures.ThreadPoolExecutor(5) as ex:
        return json.dumps(dict(ex.map(one, IGSTC_PAGES)))


def parse_igstc(raw):
    pages = json.loads(raw)
    out = []
    for key, page in pages.items():
        title, path, label = IGSTC_PAGES[key]
        url = IGSTC_BASE + path
        # body starts after the header address
        p = text(page).split("Gurgaon - 122003, India", 1)[-1]
        if key == "workshop":
            if not re.search(r"31st January and 31st July", p):
                raise ValueError("IGSTC workshop deadlines changed")
            today = datetime.date.today()
            closing = min(
                next_annual_date(31, 1, today), next_annual_date(31, 7, today)
            )
            out.append(
                call(
                    "IGSTC",
                    title,
                    url,
                    None,
                    closing,
                    "Twice-yearly deadlines (31 Jan, 31 Jul); joint Indian + German coordinators",
                    total_funding="≈ €30,000 / ₹25 lakh per workshop",
                    stype="Mobility / travel",
                )
            )
        elif key == "sing":
            # ponytail: pause notice is the only open/closed signal
            if p and not re.search(r"restructuring|not accepting|closed", p, re.I):
                out.append(
                    call("IGSTC", title, url, None, None, "Rolling", rolling=True)
                )
        else:
            closing = _first_labeled_date(p, label)
            if closing:
                out.append(
                    call("IGSTC", f"{title} ({closing[:4]})", url, None, closing)
                )
    if not out:
        raise ValueError("IGSTC parsed 0 calls")
    return out


IBRO_SKIP = re.compile(
    r"travel|training|undergraduate|stipend|exchange fellowship|brain awareness", re.I
)
IBRO_REGION_OK = re.compile(r"international|asia|global|low.? and middle|lmic", re.I)


def parse_ibro(page):
    if "clickable-tile" not in page:
        raise ValueError("IBRO open-calls layout changed")
    out = []
    for href, tile in re.findall(
        r'<a class="clickable-tile" href="([^"]+)">(.*?)</a>', page, re.S
    ):
        title = text((re.search(r"<h3[^>]*>(.*?)</h3>", tile, re.S) or [None, ""])[1])
        p = text(tile)

        def field(name):
            m = re.search(
                rf"{name}:\s*(.*?)(?=\s+(?:Grant aim|Grant type|Open to|Application start date|Application deadline|Status):|$)",
                p,
            )
            return m.group(1).strip() if m else ""

        if not title or IBRO_SKIP.search(title) or "Open" not in field("Status"):
            continue
        if not IBRO_REGION_OK.search(field("Open to")):
            continue
        closing = parse_date(field("Application deadline"))
        if not closing:
            continue
        out.append(
            call(
                "IBRO",
                title,
                href,
                parse_date(field("Application start date")),
                closing,
                eligibility=f"Open to: {field('Open to')}",
            )
        )
    return out


BMF_BASE = "https://www.biocodexmicrobiotafoundation.com/"
BMF_PAGES = {  # national grants are country-restricted
    "Gut Microbiota International Call for Projects": "international-research-grant/international-call-projects",
    "Microbiota & Women's Health International Call for Projects": "women-health-award/microbiota-womens-health-international-call-projects",
}


def fetch_bmf(url):
    with concurrent.futures.ThreadPoolExecutor(2) as ex:
        return json.dumps(
            dict(
                zip(
                    BMF_PAGES,
                    ex.map(lambda p: get(BMF_BASE + p, timeout=25), BMF_PAGES.values()),
                )
            )
        )


def parse_bmf(raw):
    out = []
    for title, page in json.loads(raw).items():
        p = text(page)
        # site writes "January15 th , 2027"
        p = re.sub(
            r"(\d)\s+(st|nd|rd|th)\b", r"\1\2", re.sub(r"([a-z])(\d)", r"\1 \2", p)
        )
        closing = _first_labeled_date(p, r"submission deadline")
        if not closing:
            continue
        theme = re.search(r"Call for Projects\s+(.{10,160}?)\s+Rules Apply", p)
        out.append(
            call(
                "BMF",
                f"{title} {int(closing[:4]) + (closing[5:7] > '06')}",
                BMF_BASE + BMF_PAGES[title],
                None,
                closing,
                theme.group(1) if theme else None,
                areas=["Life sciences & biotech", "Health & medicine"],
            )
        )
    if not out:
        raise ValueError("Biocodex Microbiota Foundation: no submission deadline found")
    return out


def parse_tbd(page):
    p = text(page)
    if "Perception Box" not in p:
        raise ValueError("Tiny Blue Dot RFP layout changed")
    m = re.search(
        rf"({MONTH_PAT}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+20\d\d)\s*(?:\([^)]*\))?\s*:\s*LOI closes",
        p,
        re.I,
    )
    if not m:
        return []
    closing = parse_date(m.group(1))
    full = re.search(
        rf"({MONTH_PAT}\.?\s+\d{{1,2}},?\s+20\d\d)\s*(?:\([^)]*\))?\s*:\s*Deadline for submitting Full Proposals",
        p,
        re.I,
    )
    note = "Anonymized LOI deadline (23:59 PDT)" + (
        f"; invited full proposals due {parse_date(full.group(1))}" if full else ""
    )
    return [
        call(
            "TBD",
            f"Tiny Blue Dot Foundation Perception Box Research Grants ({closing[:4]} RFP)",
            SOURCES["TBD"]["url"],
            None,
            closing,
            note,
            total_funding="Up to US$900,000 over 3 years (incl. ≤15% overhead)",
            duration="Up to 3 years",
        )
    ]


# ---------------------------------------------------------------------------
# India-direct life-science, biomedical, ecology & innovation funders
# ---------------------------------------------------------------------------


def _pair_open_year(open_md, closing_iso):
    """Resolve an opening 'Day Month' or 'Month Day' without a year against closing_iso."""
    if not open_md or not closing_iso:
        return None
    yr = int(closing_iso[:4])
    d = parse_date(f"{open_md} {yr}")
    if d and d > closing_iso:
        d = parse_date(f"{open_md} {yr - 1}")
    return d


def parse_dop(page):
    if "Promotion of Research and Innovation" not in page and "PRIP" not in page:
        raise ValueError("DoP schemes page layout changed")
    m = re.search(
        r"Promotion of Research and Innovation in Pharma MedTech Sector\s*\(PRIP\).{0,2500}?</tr>",
        page,
        re.S | re.I,
    )
    if not m:
        return []
    row = m.group(0)
    gm = re.search(r'href="([^"]*Scheme_Guidelines[^"]*\.pdf)"', row, re.I)
    url = (
        urllib.parse.urljoin(SOURCES["DOP"]["url"], html.unescape(gm.group(1)))
        if gm
        else SOURCES["DOP"]["url"]
    )
    p = text(row)
    today = datetime.date.today().isoformat()
    closing = None
    for dm in DEADLINE.finditer(p):
        d = parse_date(dm.group(0))
        if d and d >= today:
            closing = d
            break
    return [
        call(
            "DOP",
            "PRIP — Promotion of Research & Innovation in Pharma MedTech Sector",
            url,
            None,
            closing,
            "Active national R&D scheme (industry/startup lead; academia collaborator-only); check PRIP Portal (prip.pharma-dept.gov.in) for call windows",
            total_funding="₹5,000 Cr outlay (up to ₹5 Cr early-stage / ₹100 Cr later-stage R&D)",
            areas=[
                "Health & medicine",
                "Life sciences & biotech",
                "Entrepreneurship & translation",
            ],
        )
    ]


def _unitaid_section(page):
    start = page.find("open-proposal-list")
    if start < 0:
        return ""
    end = page.find("Previous funding opportunities", start)
    return page[start : end if end > start else start + 40000]


def fetch_unitaid(url):
    index = get(url, timeout=25)
    links = sorted(
        {
            html.unescape(m.group(1))
            for m in re.finditer(
                r'href="(https://unitaid\.org/call-for-proposal/[^"]+)"', _unitaid_section(index), re.I
            )
        }
    )
    return json.dumps({"index": index, "details": fetch_details(links[:10], timeout=20)})


def parse_unitaid(raw):
    if raw.lstrip().startswith("{"):
        doc = json.loads(raw)
        page, details = doc.get("index") or "", doc.get("details") or {}
    else:
        page, details = raw, {}
    if "open-proposal-list" not in page and "Calls for proposals" not in page:
        raise ValueError("Unitaid calls-for-proposals page layout changed")
    sec = _unitaid_section(page)
    if not sec:
        return []
    out = []
    seen = set()
    for blk in re.split(r'<div class="item(?:\s|")', sec)[1:]:
        tm = re.search(r"<h4[^>]*>(.*?)</h4>", blk, re.S | re.I)
        lm = re.search(r'href="(https://unitaid\.org/call-for-proposal/[^"]+)"', blk, re.I)
        if not tm or not lm:
            continue
        url = html.unescape(lm.group(1))
        det_m = re.search(
            r'<h[12][^>]*proposals-post-title[^>]*>(.*?)</h[12]>',
            details.get(url) or "",
            re.S | re.I,
        )
        title = (
            text(det_m.group(1))
            if det_m
            else re.sub(r"(?:\.{3}|…)\s*$", "", text(tm.group(1))).strip()
        )
        if not title or url in seen:
            continue
        seen.add(url)
        dm = re.search(r"<h5[^>]*>\s*Deadline\s*</h5>\s*<p[^>]*>(.*?)</p>", blk, re.S | re.I)
        closing = parse_date(text(dm.group(1))) if dm else None
        out.append(
            call(
                "UNITAID",
                title,
                url,
                None,
                closing,
                "12:00 CET deadline; focus on LMICs including India",
                areas=["Health & medicine"],
                stype="RFP / EoI (commissioned work)",
            )
        )
    return out


def parse_gacd(page):
    if "GACD" not in page or "Active calls" not in page:
        raise ValueError("GACD current-funding-calls page layout changed")
    links = re.findall(r'href="(/funding/current-funding-calls/[^"]+)"', page, re.I)
    p = text(page)
    sec = p.split("Active calls", 1)[-1]
    sec = sec.split("Would this content be useful", 1)[0]
    out = []
    for m in re.finditer(
        r"The\s+(\d+(?:st|nd|rd|th))\s+GACD\s+Call\s+([^:.]{6,120}?)(?::|\s+remains|\s+submissions)(.*?)(?=The\s+\d+(?:st|nd|rd|th)\s+GACD\s+Call|$)",
        sec,
        re.I,
    ):
        ord_n, topic, body = m.group(1), m.group(2).strip(), m.group(3)
        jm = re.search(
            r"joint process call will open on\s+([^.]{6,40}?)\s+and close on\s+([^.]{6,40}?)(?:\.|$)",
            body,
            re.I,
        )
        pm = re.search(
            r"opened on\s+([^.]{6,40}?)\s+and will close on\s+([^.]{6,40}?)(?:\.|$)",
            body,
            re.I,
        )
        m = jm or pm
        opening, closing = (parse_date(m.group(1)), parse_date(m.group(2))) if m else (None, None)
        if not closing:
            continue
        par_close = parse_date(pm.group(2)) if (jm and pm) else None
        note = "Joint process call (ICMR, India participating)"
        if par_close:
            note += f"; parallel Horizon Europe track closes {par_close}"
        num = re.match(r"\d+", ord_n).group(0)
        slug_link = next((l for l in links if f"/{num}" in l), None)
        url = (
            urllib.parse.urljoin("https://www.gacd.org", slug_link)
            if slug_link
            else SOURCES["GACD"]["url"]
        )
        out.append(
            call(
                "GACD",
                f"GACD {ord_n} Call: {topic}",
                url,
                opening,
                closing,
                note,
                areas=["Health & medicine"],
            )
        )
    return out


CUREPSP_URLS = {
    "biomarker": "https://www.psp.org/biomarker-accelerator-application",
    "researchers": "https://www.psp.org/for-researchers",
}


def fetch_curepsp(url):
    return json.dumps(fetch_pages(CUREPSP_URLS))


def parse_curepsp(raw):
    pages = json.loads(raw)
    if not isinstance(pages, dict) or not pages:
        raise ValueError("CurePSP payload invalid")
    out = []
    bio = pages.get("biomarker") or ""
    if bio:
        if "Biomarker Accelerator" not in bio:
            raise ValueError("CurePSP Biomarker Accelerator page layout changed")
        p = text(bio)
        closing = _first_labeled_date(p, r"Due|Deadline|Letters of Intent\s*\|\s*Due", window=60)
        if closing:
            out.append(
                call(
                    "CUREPSP",
                    "CurePSP Biomarker Accelerator Program",
                    CUREPSP_URLS["biomarker"],
                    None,
                    closing,
                    "Letter of Intent (LOI) deadline; full-time faculty & employees worldwide eligible",
                    total_funding="Up to $500,000",
                    areas=["Health & medicine", "Life sciences & biotech"],
                )
            )
    res = pages.get("researchers") or ""
    if res and "New Investigator Award" in res:
        p = text(res)
        idx = p.find("New Investigator Award")
        sec = p[idx : idx + 600]
        closing = _first_labeled_date(sec, r"Apply on ProposalCentral by|deadline|due", window=60)
        if closing:
            out.append(
                call(
                    "CUREPSP",
                    "CurePSP New Investigator Award",
                    CUREPSP_URLS["researchers"],
                    None,
                    closing,
                    "5:00 PM US ET via ProposalCentral",
                    eligibility="Early-career investigators (incl. postdocs & fellows transitioning to independence) at academic & non-profit institutions worldwide (for-profit biotech ineligible)",
                    total_funding="Up to $100,000",
                    duration="1–2 years",
                    areas=["Health & medicine", "Life sciences & biotech"],
                )
            )
    return out


def parse_runx1(page):
    if "RUNX1" not in page:
        raise ValueError("RUNX1 researchers page layout changed")
    p = text(page)
    # skip RRP-Blood Cancer UK; UK-lead-only
    idx = p.find("RRP-ALSF Early Career Investigator")
    if idx < 0:
        return []
    sec = p[idx : idx + 1200]
    uk = sec.find("RRP-Blood Cancer UK")
    if uk > 0:
        sec = sec[:uk]
    closing = _first_labeled_date(sec, r"Application Deadline|Deadline|closes?", window=60)
    if not closing:
        return []
    return [
        call(
            "RUNX1",
            "RRP–ALSF RUNX1 Early Career Investigator (ECI) Grant",
            SOURCES["RUNX1"]["url"],
            None,
            closing,
            "Submitted via ProposalCentral (Alex's Lemonade Stand Foundation); open globally",
            total_funding="Up to $180,000 over 3 years",
            duration="3 years",
            areas=["Health & medicine", "Life sciences & biotech"],
        )
    ]


def parse_rainwater(page):
    if "Sprint to Lead" not in page and "Rainwater" not in page:
        raise ValueError("Rainwater S2L page layout changed")
    p = text(page)
    m = re.search(
        r"Letter of Intent Submission Dates\s+([A-Za-z]+\s+\d{1,2},?\s+20\d\d)\s*[–—-]\s*([A-Za-z]+\s+\d{1,2},?\s+20\d\d)",
        p,
        re.I,
    )
    opening = parse_date(m.group(1)) if m else None
    closing = parse_date(m.group(2)) if m else _first_labeled_date(p, r"Letter of Intent.*?Deadline|LOI.*?Due", window=60)
    if not closing:
        return []
    fm = re.search(r"up to\s+(\$[\d,]+)\s+in direct costs", p, re.I)
    funding = f"Up to {fm.group(1)} direct costs (1 year)" if fm else "Up to $400,000 direct costs (1 year)"
    return [
        call(
            "RAINWATER",
            "Rainwater Tauopathy Sprint-to-Lead (S2L) Drug Discovery Grant",
            SOURCES["RAINWATER"]["url"],
            opening,
            closing,
            "LOI deadline; global academic, non-profit & biotech PIs eligible",
            total_funding=funding,
            duration="1 year",
            areas=["Health & medicine", "Life sciences & biotech"],
        )
    ]


def fetch_targetals(url):
    index = get(url, timeout=25)
    if "Target ALS" not in index:
        raise ValueError("Target ALS grants page layout changed")
    start = index.find("Open Funding Opportunities")
    end = index.find("Recently Closed Funding Opportunities", start) if start >= 0 else -1
    sec = index[start : end if end > start else start + 25000] if start >= 0 else ""
    links = sorted(
        {
            m.group(1)
            for m in re.finditer(r'href="(https://targetals\.org/grants/[^"/]+/)"', sec, re.I)
        }
    )
    details = {}
    if links:
        with concurrent.futures.ThreadPoolExecutor(4) as ex:
            for u, body in zip(links[:10], ex.map(lambda l: get(l, timeout=25), links[:10])):
                details[u] = body
    return json.dumps({"index": index, "details": details})


def parse_targetals(raw):
    doc = json.loads(raw)
    index = doc.get("index") or ""
    details = doc.get("details") or {}
    if "Target ALS" not in index:
        raise ValueError("Target ALS payload invalid")
    idx_plain = text(index)
    out = []
    for url, page in details.items():
        hm = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S | re.I)
        title = text(hm.group(1)) if hm else ""
        if not title:
            continue
        p = text(page)
        if re.search(r"this is an in-kind grant|no funding will be provided directly", p, re.I):
            continue
        loi_m = re.search(
            rf"({MONTH_PAT}\.?\s+\d{{1,2}},?\s+20\d\d)\s+Letter of Intent\s*\(LOI\)\s*Submission Deadline",
            p,
            re.I,
        )
        closing = parse_date(loi_m.group(1)) if loi_m else _first_labeled_date(p, r"LOI.*?Deadline|Submission Deadline", window=60)
        if not closing:
            continue
        full_m = re.search(
            rf"({MONTH_PAT}\.?\s+\d{{1,2}},?\s+20\d\d)\s+Full Proposal Submission Deadline",
            p,
            re.I,
        )
        open_m = re.search(
            rf"{re.escape(title)}\s+OPEN\s+({MONTH_PAT}\.?\s+\d{{1,2}},?\s+20\d\d)",
            idx_plain,
            re.I,
        )
        opening = parse_date(open_m.group(1)) if open_m else None
        full_d = parse_date(full_m.group(1)) if full_m else None
        note = "LOI submission deadline; open to investigators worldwide"
        if full_d:
            note = f"LOI due {closing}; invited full proposals due {full_d}"
        industry = "industry-led" in title.lower()
        fm = re.search(r"up to\s+(\$[\d,]+(?:\s*/\s*year|\s+per\s+year)?)", p, re.I)
        funding = f"Up to {fm.group(1)}" if fm else ("Up to $400,000/year (consortia)" if industry else None)
        elig = (
            "Worldwide eligible, but requires a 3–4 lab consortium led by a biotech/pharma industry Project Leader (academic labs join as collaborators)"
            if industry
            else None
        )
        out.append(
            call(
                "TARGETALS",
                f"Target ALS — {title}",
                url,
                opening,
                closing,
                note,
                eligibility=elig,
                total_funding=funding,
                areas=["Health & medicine", "Life sciences & biotech"],
            )
        )
    return out


FFB_FUNDING = {
    "career development": ("$75,000/year for 5 years ($375,000)", "5 years"),
    "individual investigator": ("~$100,000/year for up to 3 years ($300,000)", "Up to 3 years"),
    "translational research": ("Up to $1,000,000 over 3 years", "Up to 3 years"),
}


def parse_ffb(page):
    if "Foundation Fighting Blindness" not in page or "Timetable of Application Deadlines" not in page:
        raise ValueError("FFB grants-and-award-programs page layout changed")
    idx = page.find("Timetable of Application Deadlines")
    tm = re.search(r"<table.*?</table>", page[idx : idx + 8000], re.S | re.I)
    if not tm:
        return []
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", tm.group(0), re.S | re.I):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)
        if len(cells) < 3:
            continue
        title = text(cells[0])
        if not title or title.lower() == "award" or re.search(r"fellowship", title, re.I):
            continue
        lm = re.search(r'href="([^"]+)"', cells[0], re.I)
        url = (
            urllib.parse.urljoin(SOURCES["FFB"]["url"], html.unescape(lm.group(1)))
            if lm
            else SOURCES["FFB"]["url"]
        )
        loi_d = parse_mdy_date(text(cells[1]))
        app_d = parse_mdy_date(text(cells[2]))
        closing = loi_d or app_d
        if not closing:
            continue
        note = (
            f"LOI deadline {loi_d}; invited full application due {app_d}"
            if loi_d and app_d and loi_d != app_d
            else "No LOI required; direct full application"
        )
        funding, dur = next(
            (v for k, v in FFB_FUNDING.items() if k in title.lower()),
            (None, None),
        )
        out.append(
            call(
                "FFB",
                f"FFB {title}",
                url,
                None,
                closing,
                note,
                total_funding=funding,
                duration=dur,
                areas=["Health & medicine", "Life sciences & biotech"],
                stype="Research grant",
            )
        )
    return out


def parse_curealz(page):
    if "CureAlz" not in page and "Cure Alzheimer" not in page:
        raise ValueError("Cure Alzheimer's Fund grant-process page layout changed")
    p = text(page)
    if re.search(r"not\s+(?:currently\s+)?accepting|applications\s+are\s+closed", p, re.I):
        return []
    if not re.search(r"rolling basis", p, re.I):
        return []
    return [
        call(
            "CUREALZ",
            "Cure Alzheimer's Fund Research Grants",
            SOURCES["CUREALZ"]["url"],
            None,
            None,
            "Rolling 1–2 page Letter of Inquiry (LOI); not-for-profit institutions worldwide eligible",
            total_funding="~$200,000/year average (flexible budget)",
            rolling=True,
            areas=["Health & medicine", "Life sciences & biotech"],
        )
    ]


def parse_aos(page):
    if "Kessel Fellowship" not in page:
        raise ValueError("AOS Kessel Fellowships page layout changed")
    p = text(page)
    m = re.search(
        rf"open on\s+(?P<open>\d{{1,2}}\s+{MONTH_PAT})\s+and\s+close on\s+(?P<close>\d{{1,2}}\s+{MONTH_PAT}\s+20\d\d)",
        p,
        re.I,
    )
    closing = parse_date(m.group("close")) if m else _first_labeled_date(p, r"close on|deadline", window=60)
    if not closing:
        return []
    opening = _pair_open_year(m.group("open"), closing) if m else None
    return [
        call(
            "AOS",
            "AOS Kessel Fellowships for Ornithological Research",
            SOURCES["AOS"]["url"],
            opening,
            closing,
            "11:59 PM US ET via AOS Member Portal; Indian citizens exempt from AOS membership (tenure-track Ph.D.-granting faculty ineligible)",
            total_funding="$15,000 ($30,000 for Arctic research)",
            duration="2 years",
            areas=["Life sciences & biotech", "Energy, climate & environment"],
            stype="Research grant",
        )
    ]


def _parse_dmy_short(s):
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", (s or "").strip())
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 100:
        y += 2000
    try:
        return datetime.date(y, mo, d).isoformat()
    except ValueError:
        return None


def parse_mbzfund(page):
    if "Mohamed bin Zayed" not in page and "Species Conservation Fund" not in page:
        raise ValueError("MBZ Species Conservation Fund page layout changed")
    p = text(page)
    out = []
    for m in re.finditer(
        r"([A-Za-z]+)\s+Window\s+Opens?\s+(\d{1,2}/\d{1,2}/\d{2,4})\s+Closes\s+(\d{1,2}/\d{1,2}/\d{2,4})",
        p,
        re.I,
    ):
        mon, o_raw, c_raw = m.group(1), m.group(2), m.group(3)
        opening = _parse_dmy_short(o_raw)
        closing = _parse_dmy_short(c_raw)
        if not closing:
            continue
        out.append(
            call(
                "MBZFUND",
                f"MBZ Species Conservation Fund — {mon} {closing[:4]} Window",
                SOURCES["MBZFUND"]["url"],
                opening,
                closing,
                "GMT deadline; global plant, animal & fungi conservation projects",
                total_funding="Up to $25,000",
                areas=["Life sciences & biotech", "Energy, climate & environment"],
            )
        )
    return out


def parse_isneph(page):
    if "ISN Clinical Research" not in page:
        raise ValueError("ISN Clinical Research Program page layout changed")
    p = text(page)
    if not (re.search(r"\bMarch 1\b", p, re.I) and re.search(r"\bMay 1\b", p, re.I)):
        raise ValueError("ISN Clinical Research annual dates changed")
    today = datetime.date.today()
    closing = next_annual_date(1, 3, today)
    full = next_annual_date(1, 5, datetime.date.fromisoformat(closing))
    return [
        call(
            "ISNEPH",
            "ISN Clinical Research Program",
            SOURCES["ISNEPH"]["url"],
            None,
            closing,
            f"Mandatory abstract to Regional Coordinator by {closing}; full application due {full} (annual)",
            total_funding="Up to $30,000",
            duration="12–36 months",
            areas=["Health & medicine"],
        )
    ]


def parse_panthera(page):
    if "Small Cat Action Fund" not in page:
        raise ValueError("Panthera Small Cat Action Fund page layout changed")
    p = text(page)
    m = re.search(
        rf"round for (?P<yr>20\d\d) will be open from (?P<open>{MONTH_PAT}\s+\d{{1,2}})\s+through\s+(?P<close>{MONTH_PAT}\s+\d{{1,2}},?\s+20\d\d)",
        p,
        re.I,
    )
    if not m:
        return []
    yr = m.group("yr")
    opening = parse_date(f"{m.group('open')} {yr}")
    closing = parse_date(m.group("close"))
    if not closing:
        return []
    return [
        call(
            "PANTHERA",
            f"Panthera Small Cat Action Fund ({yr})",
            SOURCES["PANTHERA"]["url"],
            opening,
            closing,
            "LOI window; in situ wild small cat conservation & research worldwide (incl. Indian species)",
            total_funding="Up to $15,000/year",
            areas=["Life sciences & biotech", "Energy, climate & environment"],
        )
    ]


MARK_URLS = {
    "endeavor": "https://themarkfoundation.org/endeavor/",
    "emerging": "https://themarkfoundation.org/emerging-leader-award-2/",
    "aspire": "https://themarkfoundation.org/aspire/",
}


def fetch_markfoundation(url):
    pages = fetch_pages(MARK_URLS)
    asp = pages.pop("aspire")
    rfp_urls = sorted(
        {
            html.unescape(u)
            for u in re.findall(
                r'href="(https://themarkfoundation\.org/[^"]*(?:request-for-proposals|rfp)[^"]*)"',
                asp,
                re.I,
            )
        }
    )
    pages["aspire_rfps"] = {u: b for u, b in fetch_details(rfp_urls[:6]).items() if b}
    return json.dumps(pages)


def parse_markfoundation(raw):
    pages = json.loads(raw)
    if not isinstance(pages, dict) or not pages:
        raise ValueError("Mark Foundation payload invalid")
    out = []
    end_p = text(pages.get("endeavor") or "")
    if "Endeavor" in end_p:
        closing = _first_labeled_date(end_p, r"Letters? of Intent.*?(?:due|deadline|no later than)", window=70)
        nxt = re.search(r"will next open in\s+([^.]{4,45}?20\d\d)", end_p, re.I)
        if closing or nxt:
            out.append(
                call(
                    "MARKFOUNDATION",
                    "Mark Foundation Endeavor Award",
                    MARK_URLS["endeavor"],
                    None,
                    closing,
                    f"LOI portal opens {nxt.group(1)} (≥2 institutions; ≤75% budget at host)"
                    if not closing and nxt
                    else "LOI deadline; collaborative multi-PI cancer teams (≥2 institutions; ≤75% budget at host)",
                    total_funding="$4,000,000 over 3 years",
                    duration="3 years",
                    areas=["Health & medicine", "Life sciences & biotech"],
                )
            )
    ela_p = text(pages.get("emerging") or "")
    if "Emerging Leader" in ela_p:
        closing = _first_labeled_date(ela_p, r"Letters? of Intent must be submitted.*?on|LOI.*?(?:due|deadline)", window=90)
        if closing:
            out.append(
                call(
                    "MARKFOUNDATION",
                    "Mark Foundation Emerging Leader Award",
                    MARK_URLS["emerging"],
                    None,
                    closing,
                    "5:00 PM US ET LOI deadline; globally open (3–8 yrs since independent lab start)",
                    total_funding="$1,000,000 over 4 years",
                    duration="4 years",
                    areas=["Health & medicine", "Life sciences & biotech"],
                )
            )
    for rfp_url, rfp_html in (pages.get("aspire_rfps") or {}).items():
        hm = re.search(r"<h1[^>]*>(.*?)</h1>", rfp_html, re.S | re.I)
        title = re.sub(r":\s*Request for Proposals$", "", text(hm.group(1)), flags=re.I) if hm else "ASPIRE Award RFP"
        rp = text(rfp_html)
        op_m = re.search(rf"({MONTH_PAT}\s+\d{{1,2}},?\s+20\d\d):\s*Applicant portal opens", rp, re.I)
        cl_m = re.search(
            rf"({MONTH_PAT}\s+\d{{1,2}},?\s+20\d\d):\s*(?:Concept letters|Letters? of intent|Applications)\s+due",
            rp,
            re.I,
        )
        closing = parse_date(cl_m.group(1)) if cl_m else None
        if closing:
            out.append(
                call(
                    "MARKFOUNDATION",
                    f"Mark Foundation — {title}",
                    rfp_url,
                    parse_date(op_m.group(1)) if op_m else None,
                    closing,
                    "Concept letter / LOI due 5:00 PM US ET; US & non-US institutions eligible",
                    total_funding="Up to $500,000 (24 months)",
                    duration="Up to 24 months",
                    areas=["Health & medicine", "Life sciences & biotech"],
                )
            )
    return out


def parse_ocra(page):
    if "Ovarian Cancer Research Alliance" not in page and "OCRA" not in page:
        raise ValueError("OCRA apply-for-a-grant page layout changed")
    p = text(page)
    # main grant cycle table; excludes the AI Accelerator Grant
    m = re.search(
        r"OCRA.?s\s+(20\d\d)\s+Grant Cycle.{0,700}?Letter of Intent\s*\(LOI\)\s*Opens\s+[A-Za-z]+,?\s+([A-Za-z]+\s+\d{1,2},?\s+20\d\d).{0,120}?Letter of Intent\s*\(LOI\)\s*Due\s+[A-Za-z]+,?\s+([A-Za-z]+\s+\d{1,2},?\s+20\d\d)",
        p,
        re.I,
    )
    if not m:
        return []
    yr, op_s, cl_s = m.group(1), m.group(2), m.group(3)
    opening, closing = parse_date(op_s), parse_date(cl_s)
    if not closing:
        return []
    return [
        call(
            "OCRA",
            f"OCRA Research Grants ({yr} Cycle — CRDG, ECIG, Health Equity & Rivkin Pilot)",
            SOURCES["OCRA"]["url"],
            opening,
            closing,
            "Annual Q1 LOI cycle (open worldwide); includes CRDG ($900k), ECIG ($450k), Health Equity ($200k) & Rivkin Pilot ($100k)",
            total_funding="$100,000–$900,000 (by track)",
            areas=["Health & medicine", "Life sciences & biotech"],
        )
    ]


def parse_wcr(page):
    if "Worldwide Cancer Research" not in page:
        raise ValueError("Worldwide Cancer Research page layout changed")
    p = text(page)
    today = datetime.date.today().isoformat()
    closing = None
    for m in DEADLINE.finditer(p):
        d = parse_date(m.group(0))
        if d and d >= today:
            closing = d
            break
    nxt = re.search(
        r"Our\s+(20\d\d)\s+Grant Round will open\s+((?:early|mid|late|spring|summer|autumn|fall|winter|in)\s+(?:next year|20\d\d|[A-Za-z]+\s+20\d\d))",
        p,
        re.I,
    )
    if not closing and not nxt:
        return []
    yr = nxt.group(1) if nxt else closing[:4]
    note = (
        f"{yr} Grant Round opening {nxt.group(2).strip()} (discovery cancer research worldwide)"
        if not closing and nxt
        else "Project grant application deadline; non-profit institutions worldwide"
    )
    return [
        call(
            "WCR",
            f"Worldwide Cancer Research — {yr} Project Grant Round",
            SOURCES["WCR"]["url"],
            None,
            closing,
            note,
            total_funding="Up to £275,000 over 3 years",
            duration="Up to 3 years",
            areas=["Health & medicine", "Life sciences & biotech"],
        )
    ]


WCRF_URLS = {
    "Regular Grant Programme (IIG & Pilot Grants)": (
        "https://www.wcrf.org/research-policy/our-grant-programmes/regular-grant-programme/",
        "Up to £500,000 (IIG, 4 yrs) / £60,000 (Pilot, 2 yrs)",
    ),
    "INSPIRE Research Challenge": (
        "https://www.wcrf.org/research-policy/our-grant-programmes/inspire-research-challenge/",
        "Up to £75,000 (1 year)",
    ),
}


def fetch_wcrf(url):
    return json.dumps(fetch_pages({k: v[0] for k, v in WCRF_URLS.items()}))


def parse_wcrf(raw):
    pages = json.loads(raw)
    if not isinstance(pages, dict) or not pages:
        raise ValueError("WCRF payload invalid")
    today = datetime.date.today().isoformat()
    out = []
    for title, page in pages.items():
        p = text(page)
        if "Timelines" not in p:
            continue
        sec = p.split("Timelines", 1)[1][:900]
        if re.search(r"have now closed|currently closed", sec, re.I):
            continue
        closing = _first_labeled_date(sec, r"deadline|closes?|due|LOI", window=80)
        if closing and closing >= today:
            url, funding = WCRF_URLS[title]
            out.append(
                call(
                    "WCRF",
                    f"WCRF {title}",
                    url,
                    None,
                    closing,
                    "Open to researchers worldwide (cancer prevention & survivorship)",
                    total_funding=funding,
                    areas=["Health & medicine"],
                )
            )
    return out


def parse_cgc(page):
    if "Cancer Grand Challenges" not in page:
        raise ValueError("Cancer Grand Challenges page layout changed")
    p = text(page)
    if re.search(r"currently no challenges open|have now closed", p, re.I):
        return []
    today = datetime.date.today().isoformat()
    closing = _first_labeled_date(p, r"Expression of Interest|EOI|deadline|closes?|due", window=80)
    if not closing or closing < today:
        return []
    return [
        call(
            "CGC",
            f"Cancer Grand Challenges ({closing[:4]} Round)",
            SOURCES["CGC"]["url"],
            None,
            closing,
            "Expression of Interest (EOI) deadline; global interdisciplinary teams",
            total_funding="Up to $25,000,000 / £20,000,000 over 5 years",
            duration="5 years",
            areas=["Health & medicine", "Life sciences & biotech"],
            stype="Centre / large programme",
        )
    ]


def parse_ash(page):
    if "Global Research Award" not in page:
        raise ValueError("ASH Global Research Award page layout changed")
    p = text(page)
    om = re.search(
        rf"(20\d\d)\s+Letters?\s+of\s+Intent\s+Submission\s+Available\s+({MONTH_PAT}\s+\d{{1,2}},?\s+20\d\d)",
        p,
        re.I,
    )
    cm = re.search(
        rf"(20\d\d)\s+Letter\s+of\s+Intent\s+Deadline.{{0,120}}?({MONTH_PAT}\s+\d{{1,2}},?\s+20\d\d)",
        p,
        re.I,
    )
    if not cm:
        return []
    cyc = cm.group(1)
    opening = parse_date(om.group(2)) if om else None
    closing = parse_date(cm.group(2))
    if not closing:
        return []
    return [
        call(
            "ASH",
            f"ASH Global Research Award ({cyc} Cycle)",
            SOURCES["ASH"]["url"],
            opening,
            closing,
            "Mandatory LOI deadline (annual Mar–Aug window); LMIC applicants also considered for $20k Explorer Pathway",
            total_funding="$100,000–$150,000 (6 months–3 years)",
            duration="6 months–3 years",
            areas=["Health & medicine"],
        )
    ]


LEDUCQ_URLS = {
    "main": "https://www.fondationleducq.org/international-networks-of-excellence-how-to-apply/how-to-apply/",
    "timetable": "https://www.fondationleducq.org/international-networks-of-excellence-how-to-apply/how-to-apply/application-timetable/",
}


def parse_leducq(page):
    tt = text(page)
    if "International Networks of Excellence" not in tt:
        raise ValueError("Leducq timetable page layout changed")
    cyc_m = re.search(r"Application Timetable\s+(20\d\d-20\d\d)", tt, re.I)
    loi_m = re.search(
        rf"Letter of Intent\s*\(LOI\)\s*Deadline\s+(?:[A-Za-z]+,?\s+)?({MONTH_PAT}\s+\d{{1,2}},?\s+20\d\d)",
        tt,
        re.I,
    )
    full_m = re.search(
        rf"Full Application Deadline\s+(?:[A-Za-z]+,?\s+)?({MONTH_PAT}\s+\d{{1,2}},?\s+20\d\d)",
        tt,
        re.I,
    )
    closing = parse_date(loi_m.group(1)) if loi_m else None
    if not closing:
        return []
    full_d = parse_date(full_m.group(1)) if full_m else None
    cyc = f" ({cyc_m.group(1)})" if cyc_m else ""
    note = "Annual LOI call typically opens in June; open globally across continents"
    if full_d:
        note = f"LOI due {closing}; invited full applications due {full_d} (next call opens June)"
    return [
        call(
            "LEDUCQ",
            f"Leducq International Networks of Excellence Program{cyc}",
            LEDUCQ_URLS["main"],
            None,
            closing,
            note,
            total_funding="$9,500,000 over 5 years",
            duration="5 years",
            areas=["Health & medicine", "Life sciences & biotech"],
            stype="Centre / large programme",
        )
    ]


ASF_URLS = {
    "Profound Autism Pilot Grants": (
        "https://autismsciencefoundation.org/apply-for-a-profound-autism-pilot-grant/",
        "Up to $35,000 (1 year)",
    ),
    "Suzanne Wright Memorial Research Accelerator Grants": (
        "https://autismsciencefoundation.org/apply-for-a-research-accelerator-grant/",
        "Up to $7,500",
    ),
}


def fetch_asf(url):
    return json.dumps(fetch_pages({k: v[0] for k, v in ASF_URLS.items()}))


def parse_asf(raw):
    pages = json.loads(raw)
    if not isinstance(pages, dict) or not pages:
        raise ValueError("ASF payload invalid")
    out = []
    for title, page in pages.items():
        p = text(page)
        if "Autism Science Foundation" not in p:
            continue
        opening = _first_labeled_date(p, r"RFA (?:to be )?released", window=50)
        closing = _first_labeled_date(p, r"Applications Due|Deadline", window=50)
        if not closing:
            continue
        url, funding = ASF_URLS[title]
        is_accel = "accelerator" in title.lower()
        out.append(
            call(
                "ASF",
                f"ASF {title} ({closing[:4]})",
                url,
                opening,
                closing,
                "Open globally to US & non-US universities/non-profits"
                + ("; requires an active funded autism grant with IRB approval" if is_accel else ""),
                total_funding=funding,
                duration="Up to primary grant IRB period" if is_accel else "1 year",
                areas=["Health & medicine"],
            )
        )
    return out


def parse_escmid(page):
    if "ESCMID" not in page or "Research Grants" not in page:
        raise ValueError("ESCMID Research Grants page layout changed")
    p = text(page)
    m = re.search(r"Individual Research Grants\s+(20\d\d)(.{0,400})", p, re.I)
    if not m:
        return []
    yr, sec = m.group(1), m.group(2)
    if re.search(r"Call is closed|applications are closed", sec, re.I):
        return []
    today = datetime.date.today().isoformat()
    closing = _first_labeled_date(sec, r"deadline|closes?|due", window=60)
    if not closing or closing < today:
        return []
    return [
        call(
            "ESCMID",
            f"ESCMID Individual Research Grants ({yr})",
            SOURCES["ESCMID"]["url"],
            None,
            closing,
            "Open to ESCMID members worldwide (discounted LMIC membership available)",
            total_funding="Up to €20,000",
            areas=["Health & medicine", "Life sciences & biotech"],
        )
    ]


def parse_gfi(page):
    if "Good Food Institute" not in page and "Research Grant Program" not in page:
        raise ValueError("GFI research grants page layout changed")
    p = text(page)
    start = p.find("Current opportunities")
    end = p.find("Recent opportunities", start) if start >= 0 else -1
    sec = p[start : end if end > start else start + 2500] if start >= 0 else p
    if re.search(
        r"application period for this grant opportunity has ended|not currently accepting|no current",
        sec,
        re.I,
    ):
        return []
    today = datetime.date.today().isoformat()
    closing = _first_labeled_date(sec, r"deadline|due|closes?|submit by", window=70)
    if not closing or closing < today:
        return []
    return [
        call(
            "GFI",
            f"GFI Alternative Protein Research Grant ({closing[:4]})",
            SOURCES["GFI"]["url"],
            None,
            closing,
            "Open-access alternative protein research; open globally",
            total_funding="Up to $250,000–$350,000",
            areas=["Agriculture & food", "Life sciences & biotech"],
        )
    ]


def parse_impetus(page):
    if "Impetus Grants" not in page:
        raise ValueError("Impetus Grants Round 4 page layout changed")
    p = text(page)
    today = datetime.date.today().isoformat()
    closing = _first_labeled_date(p, r"deadline|applications close|due", window=60)
    if closing and closing < today:
        closing = None
    raising = bool(re.search(r"Once commitments reach|We.re raising", p, re.I))
    if not closing and not raising:
        return []
    note = (
        "Forthcoming Round 4 ($15M pool for ~50 open-source aging datasets; opens once commitments reach target)"
        if not closing
        else "Impetus Grants Round 4 open for aging & longevity research proposals worldwide"
    )
    return [
        call(
            "IMPETUS",
            "Impetus Grants Round 4 — Open-Source Aging Datasets for AI",
            SOURCES["IMPETUS"]["url"],
            None,
            closing,
            note,
            total_funding="$15M round pool (grants typically up to $500,000)",
            areas=[
                "Life sciences & biotech",
                "AI, data & computing",
                "Health & medicine",
            ],
        )
    ]


def parse_bgci(page):
    if "Global Botanic Garden Fund" not in page:
        raise ValueError("BGCI Global Botanic Garden Fund page layout changed")
    today = datetime.date.today().isoformat()
    # per section, so another track's closed banner can't hide an open one
    sections = re.findall(r'<section[^>]*class="[^"]*section-topic[^"]*"[^>]*>(.*?)</section>', page, re.S | re.I)
    chunks = [text(s) for s in sections if "Leon Levy" not in s] or [text(page)]
    best = None
    for chunk in chunks:
        if re.search(r"now closed|currently closed", chunk, re.I):
            continue
        d = _first_labeled_date(chunk, r"deadline|closes?|due", window=60)
        if d and d >= today and (best is None or d < best):
            best = d
    if not best:
        return []
    return [
        call(
            "BGCI",
            f"BGCI Global Botanic Garden Fund ({best[:4]})",
            SOURCES["BGCI"]["url"],
            None,
            best,
            "Plant conservation grants for botanic gardens, arboreta & seed banks worldwide (BGCI membership required for disbursement)",
            total_funding="USD $750–$5,000 (up to $6,500 for GGI/GCC)",
            areas=["Life sciences & biotech", "Energy, climate & environment"],
        )
    ]


SOURCES = {
    # Indian public agencies
    "ANRF": {
        "url": "https://anrfonline.in/ANRF/resources/app_srv/serb/gl/jssrc/schemeinterval.js",
        "portal": "https://anrfonline.in/ANRF/HomePage",
        "parse": parse_anrf,
    },
    "ICMR": {"url": "https://www.icmr.gov.in/call-for-proposals", "parse": parse_icmr},
    "DBT": {
        "url": "https://dbt.gov.in/data-view?name=whats-new",
        "portal": "https://dbt.gov.in/",
        "parse": parse_dbt,
    },
    "DST": {
        "url": "https://www.dst.gov.in/cms/wp-json/post-page/initiatives?limit=100&page=1&order=&search=",
        "portal": "https://www.dst.gov.in/",
        "parse": parse_dst,
        "fetch": fetch_dst,
    },
    "ONLINEDST": {
        "url": "https://onlinedst.gov.in/",
        "parse": parse_onlinedst,
        "allow_empty": True,
    },
    "BIRAC": {"url": "https://birac.nic.in/cfp.php", "parse": parse_birac},
    "DHR": {
        "url": "https://schemes.dhr.gov.in/",
        "parse": parse_dhr,
        "allow_empty": True,
    },
    "CSIR": {
        "url": "https://csirhrdg.res.in/Home/Index",
        "parse": parse_csir,
        "allow_empty": True,
    },
    "ICSSR": {"url": "https://icssr.org/", "parse": parse_icssr, "allow_empty": True},
    "BRNS": {
        "url": "https://brns.res.in/",
        "parse": parse_brns,
        "fetch": fetch_brns,
        "allow_empty": True,
    },
    "SPARC": {
        "url": "https://sparc.iitkgp.ac.in/",
        "parse": parse_sparc,
        "allow_empty": True,
    },
    # Indian & joint philanthropies
    "IA": {
        "url": "https://api.indiaalliance.org/web/Fetch_All_Phase3",
        "portal": "https://www.indiaalliance.org/phase-iii/competitions",
        "parse": parse_india_alliance,
        "fetch": lambda u: post_json(u, {}),
    },
    "BFI": {
        "url": "https://blockchainforimpact.in/open-call",
        "parse": parse_bfi,
        "allow_empty": True,
    },
    "IHF": {
        "url": "https://www.indiahealthfund.org/request-for-proposals/",
        "parse": parse_ihf,
        "allow_empty": True,
    },
    # International science, single-cell & fast-grant philanthropies
    "CZI": {
        "url": "https://chanzuckerberg.com/wp-json/wp/v2/czi_rfa?per_page=25&orderby=date&order=desc",
        "portal": "https://chanzuckerberg.com/rfa/",
        "parse": parse_czi,
        "allow_empty": True,
    },
    "BIOHUB": {
        "url": "https://biohub.org/funding/",
        "parse": parse_biohub,
        "fetch": fetch_biohub,
        "allow_empty": True,
    },
    "BISWAS": {
        "url": "https://www.biswasfamilyfoundation.org/science/fast-grants",
        "parse": parse_biswas,
        "allow_empty": True,
    },
    "EVINDIA": {
        "url": "https://mercatus.tfaforms.net/5099527",
        "portal": "https://www.mercatus.org/emergent-ventures",
        "parse": parse_evindia,
        "allow_empty": True,
    },
    "WELLCOME": {
        "url": "https://wellcome.org/research-funding/schemes",
        "parse": parse_wellcome,
        "fetch": fetch_wellcome,
        "allow_empty": True,
    },
    "WELLCOMELEAP": {
        "url": "https://wellcomeleap.org/wp-json/wp/v2/pages?per_page=100&orderby=modified&order=desc&_fields=slug,link,title,modified",
        "portal": "https://wellcomeleap.org/programs/",
        "parse": parse_wellcomeleap,
        "fetch": fetch_wellcomeleap,
        "allow_empty": True,
    },
    "COEFF": {
        "url": "https://coefficientgiving.org/apply-for-funding/",
        "parse": parse_coeff,
        "allow_empty": True,
    },
    "SLOAN": {
        "url": "https://sloan.org/grants/open-calls",
        "parse": parse_sloan,
        "allow_empty": True,
    },
    "SIMONS": {
        "url": "https://www.simonsfoundation.org/funding-opportunities/?status=Open",
        "parse": parse_simons,
        "fetch": fetch_simons,
        "allow_empty": True,
    },
    # Global public health, genomics & multilateral funders
    "GC": {
        "url": "https://www.grandchallenges.org/grant-opportunities",
        "parse": parse_grand_challenges,
        "allow_empty": True,
    },
    "GCC": {
        "url": "https://www.grandchallenges.ca/apply-for-funding/",
        "parse": parse_gcc,
        "allow_empty": True,
    },
    "CEPI": {
        "url": "https://cepi.net/calls-for-proposals",
        "parse": parse_cepi,
        "allow_empty": True,
    },
    "IDRC": {
        "url": "https://idrc-crdi.ca/en/funding",
        "parse": parse_idrc,
        "allow_empty": True,
    },
    "ICGEB": {
        "url": "https://www.icgeb.org/grants/",
        "parse": parse_icgeb,
        "allow_empty": True,
    },
    "EMBO": {
        "url": "https://www.embo.org/funding/fellowships-grants-and-career-support/global-investigator-network/",
        "parse": parse_embo,
        "allow_empty": True,
    },
    "HFSP": {
        "url": "https://www.hfsp.org/funding/hfsp-funding/research-grants",
        "parse": parse_hfsp,
        "fetch": fetch_hfsp,
    },
    "CEFIPRA": {
        "url": "https://www.cefipra.org/",
        "parse": parse_cefipra,
        "fetch": fetch_cefipra,
        "allow_empty": True,
    },
    "FOGARTY": {
        "url": "https://www.fic.nih.gov/Funding/Pages/Fogarty-Funding-Opps.aspx",
        "parse": parse_fogarty,
        "fetch": fetch_fogarty,
        "allow_empty": True,
    },
    "NIH": {
        "url": "https://api.grants.gov/v1/api/search2",
        "portal": "https://www.grants.gov/search-grants",
        "parse": parse_nih,
        "fetch": fetch_nih,
        "allow_empty": True,
    },
    "HORIZON": {
        "url": "https://api.tech.ec.europa.eu/search-api/prod/rest/search",
        "portal": "https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen/home",
        "parse": parse_horizon,
        "fetch": fetch_horizon,
        "allow_empty": True,
    },
    # Open-source scientific software & industry research
    "RCONSORTIUM": {
        "url": "https://r-consortium.org/all-projects/callforproposals.html",
        "parse": parse_rconsortium,
        "allow_empty": True,
    },
    "NUMFOCUS": {
        "url": "https://numfocus.org/programs/small-development-grants",
        "parse": parse_numfocus,
        "allow_empty": True,
    },
    "OS4SCIENCE": {
        "url": "https://os4science.org/wp-json/wp/v2/funding_opportunity?per_page=50&orderby=date&order=desc",
        "portal": "https://os4science.org/apply-for-funding/",
        "parse": parse_os4science,
        "allow_empty": True,
    },
    "CATALYST": {
        "url": "https://researchsoftwarecatalyst.fund/",
        "parse": parse_catalyst,
        "allow_empty": True,
    },
    "CURIOSS": {
        "url": "https://curioss.org/resources/funding-opportunities",
        "parse": parse_curioss,
        "allow_empty": True,
    },
    "FLOSSFUND": {
        "url": "https://floss.fund/",
        "parse": parse_flossfund,
        "allow_empty": True,
    },
    "FOSSUNITED": {
        "url": "https://fossunited.org/grants",
        "parse": parse_fossunited,
        "allow_empty": True,
    },
    "SOVEREIGNTECH": {
        "url": "https://www.sovereign.tech/programs/fund",
        "parse": parse_sovereigntech,
        "allow_empty": True,
    },
    "NLNET": {
        "url": "https://nlnet.nl/propose/",
        "parse": parse_nlnet,
        "allow_empty": True,
    },
    "AMAZON": {
        "url": "https://www.amazon.science/research-awards/call-for-proposals.rss",
        "portal": "https://www.amazon.science/research-awards/call-for-proposals",
        "parse": parse_amazon_rss,
        "allow_empty": True,
    },
    "GOOGLE": {
        "url": "https://research.google/programs-and-events/google-academic-research-awards/",
        "parse": parse_google_ara,
        "allow_empty": True,
    },
    "IGSTC": {
        "url": IGSTC_BASE + "open_call",
        "fetch": fetch_igstc,
        "parse": parse_igstc,
    },
    "IBRO": {
        "url": "https://ibro.org/grants/?tab=open-calls",
        "parse": parse_ibro,
        "allow_empty": True,
    },
    "BMF": {
        "url": BMF_BASE + "international-research-grant",
        "fetch": fetch_bmf,
        "parse": parse_bmf,
    },
    "TBD": {
        "url": "https://www.tinybluedotfoundation.org/research/rfp",
        "parse": parse_tbd,
        "allow_empty": True,
    },
    # Indian public & global life-science grant funders
    "DOP": {
        "url": "https://www.pharma-dept.gov.in/en/schemes",
        "parse": parse_dop,
        "allow_empty": True,
    },
    "UNITAID": {
        "url": "https://unitaid.org/calls-for-proposals/",
        "fetch": fetch_unitaid,
        "parse": parse_unitaid,
        "allow_empty": True,
    },
    "GACD": {
        "url": "https://www.gacd.org/funding/current-funding-calls",
        "parse": parse_gacd,
        "allow_empty": True,
    },
    "CUREPSP": {
        "url": CUREPSP_URLS["biomarker"],
        "portal": CUREPSP_URLS["researchers"],
        "fetch": fetch_curepsp,
        "parse": parse_curepsp,
        "allow_empty": True,
    },
    "RUNX1": {
        "url": "https://www.runx1-fpd.org/runx1-researchers",
        "parse": parse_runx1,
        "allow_empty": True,
    },
    "RAINWATER": {
        "url": "https://rainwatercharitablefoundation.org/medical-research-program/s2l/",
        "parse": parse_rainwater,
        "allow_empty": True,
    },
    "TARGETALS": {
        "url": "https://targetals.org/grants/",
        "fetch": fetch_targetals,
        "parse": parse_targetals,
        "allow_empty": True,
    },
    "FFB": {
        "url": "https://www.fightingblindness.org/grants-and-award-programs",
        "parse": parse_ffb,
        "allow_empty": True,
    },
    "CUREALZ": {
        "url": "https://curealz.org/the-research/grant-process/",
        "parse": parse_curealz,
        "allow_empty": True,
    },
    "AOS": {
        "url": "https://americanornithology.org/awards-grants/research-grants/kessel-fellowships/",
        "parse": parse_aos,
        "allow_empty": True,
    },
    "MBZFUND": {
        "url": "https://www.speciesconservation.org/biodiversity-nature-people/conservation-philanthropy/grants/",
        "parse": parse_mbzfund,
        "allow_empty": True,
    },
    "ISNEPH": {
        "url": "https://www.theisn.org/in-action/grants/isn-clinical-research/",
        "parse": parse_isneph,
        "allow_empty": True,
    },
    "PANTHERA": {
        "url": "https://panthera.org/small-cat-action-fund",
        "parse": parse_panthera,
        "allow_empty": True,
    },
    "MARKFOUNDATION": {
        "url": MARK_URLS["endeavor"],
        "fetch": fetch_markfoundation,
        "parse": parse_markfoundation,
        "allow_empty": True,
    },
    "OCRA": {
        "url": "https://ocrahope.org/research/information-for-researchers/apply-for-a-grant/",
        "parse": parse_ocra,
        "allow_empty": True,
    },
    "WCR": {
        "url": "https://www.worldwidecancerresearch.org/for-researchers/",
        "parse": parse_wcr,
        "allow_empty": True,
    },
    "WCRF": {
        "url": WCRF_URLS["Regular Grant Programme (IIG & Pilot Grants)"][0],
        "fetch": fetch_wcrf,
        "parse": parse_wcrf,
        "allow_empty": True,
    },
    "CGC": {
        "url": "https://www.cancergrandchallenges.org/apply-for-a-challenge",
        "parse": parse_cgc,
        "allow_empty": True,
    },
    "ASH": {
        "url": "https://www.hematology.org/career-advancement/awards-and-training-programs/career-enhancement-and-training/global-research-award",
        "parse": parse_ash,
        "allow_empty": True,
    },
    "LEDUCQ": {
        "url": LEDUCQ_URLS["timetable"],
        "portal": LEDUCQ_URLS["main"],
        "parse": parse_leducq,
        "allow_empty": True,
    },
    "ASF": {
        "url": ASF_URLS["Profound Autism Pilot Grants"][0],
        "fetch": fetch_asf,
        "parse": parse_asf,
        "allow_empty": True,
    },
    "ESCMID": {
        "url": "https://www.escmid.org/science-research/grants-awards/research-grants/",
        "parse": parse_escmid,
        "allow_empty": True,
    },
    "GFI": {
        "url": "https://gfi.org/researchgrants/",
        "parse": parse_gfi,
        "allow_empty": True,
    },
    "IMPETUS": {
        "url": "https://norn.group/impetus-grants/round-4",
        "parse": parse_impetus,
        "allow_empty": True,
    },
    "BGCI": {
        "url": "https://www.bgci.org/our-work/sharing-knowledge-and-resources/global-botanic-garden-fund/",
        "parse": parse_bgci,
        "allow_empty": True,
    },
}


def current_rounds(found):
    """One record per id: agencies list earlier rounds of a scheme under the same title."""
    best = {}
    for c in found:
        if c["id"] not in best or (c["closing_date"] or "") > (
            best[c["id"]]["closing_date"] or ""
        ):
            best[c["id"]] = c
    return list(best.values())


def stable(doc):
    """doc without the fields that change on every run."""
    return {
        "sources": {
            k: {f: v for f, v in s.items() if f != "checked"}
            for k, s in doc.get("sources", {}).items()
        },
        "calls": [
            {f: v for f, v in c.items() if f != "last_seen"} for c in doc["calls"]
        ],
    }


OLD_DELIST_NOTES = {
    "No longer listed on agency page",
    "No longer listed as open on agency page",
}


def merge(calls, name, found, today):
    """Fold one healthy scrape into calls (id -> record).

    A call's listing state is explicit: a record without "delisted" is on the agency page;
    one with "delisted": <date> dropped out of a healthy scrape that day. Reappearing replaces
    the record, which clears it. Readers derive open/closed from closing_date, rolling and delisted.
    """
    fresh_ids = {c["id"] for c in found}
    for cid, c in calls.items():
        if c.get("source") == "scraper:" + name and cid not in fresh_ids:
            c.setdefault("delisted", today)
            if c.get("deadline_note") in OLD_DELIST_NOTES:
                c.pop("deadline_note")
    for c in found:
        c["first_seen"] = calls.get(c["id"], {}).get("first_seen", today)
        c["last_seen"] = today
        calls[c["id"]] = c


def _scrape_one(name, spec, prev, now, cutoff):
    url = spec["url"]
    fetch_fn = spec.get("fetch") or get
    allow_empty = spec.get("allow_empty", False)
    try:
        raw = fetch_fn(url)
        parsed = spec["parse"](raw)
        found = [
            c
            for c in current_rounds(parsed)
            if (not c["closing_date"] or c["closing_date"] >= cutoff)
            and (
                not c["opening_date"]
                or c["closing_date"]
                or c.get("rolling")
                or c["opening_date"] >= cutoff
            )
        ]
        if not found and not allow_empty:
            raise ValueError("parsed 0 calls: page layout probably changed")
        return (
            name,
            found,
            {"ok": True, "count": len(found), "checked": now, "url": url},
        )
    except Exception as e:
        return (
            name,
            None,
            {
                "ok": False,
                "error": f"{type(e).__name__}: {e}"[:200],
                "checked": now,
                "url": url,
                "last_ok": prev.get("checked")
                if prev.get("ok")
                else prev.get("last_ok"),
            },
        )


SOFT_404_TITLE = re.compile(
    r"<title[^>]*>[^<]*(?:\b404\b|page not found|not found|file not found)[^<]*</title>",
    re.I,
)
LINK_CHECK_INCOMPLETE_HOSTS = {"www.grants.gov"}


def _is_dead_url(url):
    """Return True only when url provably returns 404/410, a soft-404 page, or a non-PDF on a .pdf URL."""
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Accept": "text/html,application/pdf,*/*"}
    )
    host = (urllib.parse.urlsplit(url).hostname or "").lower()

    def _open(ctx=None):
        with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
            final_u = r.geturl()
            raw = r.read(32000)
            if "/404" in urllib.parse.urlsplit(final_u).path:
                return True
            if url.lower().endswith(".pdf") and not raw.startswith(b"%PDF"):
                return True
            if not url.lower().endswith(".pdf"):
                b = raw.decode("utf-8", "replace")
                if SOFT_404_TITLE.search(b):
                    return True
            return False

    try:
        return _open()
    except urllib.error.HTTPError as e:
        return e.code in (404, 410)
    except Exception as e:
        cause = getattr(e, "reason", e)
        if isinstance(cause, ssl.SSLError) and (
            _is_legacy_tls_host(url) or host in LINK_CHECK_INCOMPLETE_HOSTS
        ):
            try:
                return _open(_legacy_ssl_context())
            except urllib.error.HTTPError as e2:
                return e2.code in (404, 410)
            except Exception:
                return False
        return False


def _verify_active_urls(results, today):
    """Fallback any active/rolling/undated call whose deep link returns 404/soft-404 to its agency portal."""
    to_check = set()
    for name, found, _ in results:
        if not found:
            continue
        portal = SOURCES[name].get("portal") or SOURCES[name]["url"]
        for c in found:
            due = c.get("closing_date")
            if (not due or due >= today) and c.get("url") and c["url"] != portal:
                to_check.add(c["url"])
    if not to_check:
        return
    with concurrent.futures.ThreadPoolExecutor(16) as ex:
        dead = {
            u for u, is_dead in zip(to_check, ex.map(_is_dead_url, to_check)) if is_dead
        }
    if not dead:
        return
    for name, found, _ in results:
        if not found:
            continue
        portal = SOURCES[name].get("portal") or SOURCES[name]["url"]
        for c in found:
            if c.get("url") in dead:
                print(f"URL_FALLBACK {name} {c['id']}: {c['url']} -> {portal}")
                c["url"] = portal


def main():
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = json.loads(OUT.read_text()) if OUT.exists() else {"calls": [], "sources": {}}
    before = json.dumps(stable(old), sort_keys=True)
    calls = {c["id"]: c for c in old["calls"]}  # delisted calls stay as history
    status = old.get("sources", {})
    today = now[:10]
    cutoff = (datetime.date.today() - datetime.timedelta(days=365)).isoformat()

    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        futs = [
            ex.submit(_scrape_one, name, spec, status.get(name, {}), now, cutoff)
            for name, spec in SOURCES.items()
        ]
        results = [f.result() for f in futs]

    _verify_active_urls(results, today)

    for name, found, st in results:
        if found is not None:
            merge(calls, name, found, today)
        status[name] = st
        print(name, st)

    # history ages out with the same 365-day window the scrape applies to fresh calls
    calls = {
        i: c
        for i, c in calls.items()
        if not c["closing_date"] or c["closing_date"] >= cutoff
    }
    doc = {
        "updated": now,
        "sources": status,
        "calls": sorted(
            calls.values(), key=lambda c: (c["closing_date"] or "9999", c["title"])
        ),
    }
    # timestamps alone do not rewrite the file, so a commit means a call or a source status changed
    if json.dumps(stable(doc), sort_keys=True) == before:
        print("no changes")
    else:
        OUT.parent.mkdir(exist_ok=True)
        OUT.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
    if not any(s["ok"] for s in status.values()):
        sys.exit("every source failed")


def selftest():
    assert (
        clean_url("https://example.org/a?utm_source=x&id=2&fbclid=y")
        == "https://example.org/a?id=2"
    )
    rounds = current_rounds(
        [
            {"id": "a", "closing_date": "2026-12-02"},
            {"id": "a", "closing_date": "2025-12-02"},
            {"id": "b", "closing_date": None},
        ]
    )
    assert [c["closing_date"] for c in rounds] == ["2026-12-02", None]
    hist = {
        "x-gone": {
            "id": "x-gone",
            "source": "scraper:X",
            "closing_date": None,
            "rolling": True,
        },
        "x-back": {
            "id": "x-back",
            "source": "scraper:X",
            "closing_date": None,
            "delisted": "2026-01-01",
            "first_seen": "2025-01-01",
        },
        "y-other": {"id": "y-other", "source": "scraper:Y", "closing_date": None},
    }
    merge(hist, "X", [{"id": "x-back", "closing_date": None}], "2026-02-02")
    assert (
        hist["x-gone"]["delisted"] == "2026-02-02" and hist["x-gone"]["rolling"] is True
    )
    assert (
        "delisted" not in hist["x-back"]
        and hist["x-back"]["first_seen"] == "2025-01-01"
    )
    assert "delisted" not in hist["y-other"]
    long = "Invitation for Expression of Interest (EoI) for Transfer of Technology of "
    assert (
        call("ICMR", long + "device A", "u", None, None)["id"]
        != call("ICMR", long + "device B", "u", None, None)["id"]
    )
    assert call("ANRF", "ARG-MATRICS", "u", None, None)["id"] == "anrf-arg-matrics"
    assert (
        call("CZI", "Single-Cell RFA", "u", None, None)["agency_group"]
        == "Foundation / philanthropy"
    )
    assert stable(
        {
            "calls": [{"id": "a", "last_seen": "x"}],
            "sources": {"S": {"ok": True, "checked": "t"}},
        }
    ) == {"calls": [{"id": "a"}], "sources": {"S": {"ok": True}}}
    assert parse_date("2026/12/21 16:59:59") == "2026-12-21"
    assert parse_date("Dec. 15, 2026") == "2026-12-15"
    assert parse_date("31-Oct-2026") == "2026-10-31"
    assert parse_date("01st October 2026") == "2026-10-01"
    assert parse_date("06-10-2026") == "2026-10-06"
    assert parse_date("till 02-December-2026 5 PM") == "2026-12-02"
    assert (
        parse_date("31-02-2026") is None
        and parse_date("no date") is None
        and parse_date("Phase 2 Decision 2027") is None
    )
    assert _is_legacy_tls_host("https://dbt.gov.in/x") and not _is_legacy_tls_host(
        "https://wellcome.org/x"
    )
    assert parse_mdy_date("02/11/2026") == "2026-02-11"
    assert set(area("AI for Single-Cell Health", "Open")) == {
        "AI, data & computing",
        "Health & medicine",
        "Life sciences & biotech",
    }
    assert parse_unix_date(1800385200) == "2027-01-19"
    assert next_annual_date(1, 5, datetime.date(2026, 12, 1)) == "2027-05-01"

    # Existing 5 GoI agencies
    a = parse_anrf(
        '"1" : [ "AI for Science", "AISE", "2026/11/20 15:50:00", "2026/12/21 16:59:59", "/ANRF/aise_anrf" ]'
    )
    assert (
        a[0]["closing_date"] == "2026-12-21"
        and a[0]["opening_date"] == "2026-11-20"
        and a[0]["areas"] == ["AI, data & computing"]
    )
    i = parse_icmr(
        '<tbody><tr><td>1</td><td>EoI for X Last Date (extended): December 15, 2026</td><td>Dec. 15, 2026</td><td></td><td><a href="/u/x.pdf">d</a></td></tr>'
    )
    assert (
        parse_icmr(
            "<tbody><tr><td>1</td><td>Call Y Last Date: November 30, 2026 till 5:00 PM</td><td></td><td></td></tr>"
        )[0]["closing_date"]
        == "2026-11-30"
    )
    assert (
        parse_icmr(
            "<tbody><tr><td>1</td><td>EoI for Z By ICMR (Last date of submission: December 07, 2026)</td><td>Dec. 07, 2026</td><td></td></tr>"
        )[0]["title"]
        == "EoI for Z By ICMR"
    )
    assert (
        i[0]["scheme_type"].startswith("RFP")
        and scheme_type("ARG-MATRICS") == "Research grant"
    )
    assert (
        i[0]["title"] == "EoI for X"
        and i[0]["closing_date"] == "2026-12-15"
        and i[0]["url"].endswith("/u/x.pdf")
    )
    d = parse_dbt(
        json.dumps(
            [
                {
                    "title": "Call for proposals on T Cell",
                    "start_date": "07-09-2026",
                    "end_date": "06-10-2026",
                    "file_url": "/a b.pdf",
                },
                {
                    "title": "Rolling Advertisement: Letter of Intent (LoI) invited for Translational Networks",
                    "start_date": "07-09-2026",
                    "end_date": "07-09-2027",
                    "file_url": "/rolling.pdf",
                },
                {
                    "title": "Result of M.K. Bhan Research Programme",
                    "start_date": "1-1-2026",
                    "end_date": "2-1-2026",
                },
            ]
        )
    )
    assert (
        len(d) == 2
        and d[0]["closing_date"] == "2026-10-06"
        and d[0]["url"] == "https://dbt.gov.in/a%20b.pdf"
        and d[1]["closing_date"] == "2027-09-07"
    )
    s = parse_dst(
        json.dumps(
            {
                "posts": [
                    {
                        "ID": 42165,
                        "post_title": "X during 25-11-2026 to 26-02-2027",
                        "post_slug": "x",
                        "acf_data": {},
                    }
                ]
            }
        )
    )
    assert (
        s[0]["url"]
        == "https://www.dst.gov.in/offerings/initiative/details/x-UjNxIDNtQWa"
        and s[0]["opening_date"] == "2026-11-25"
        and s[0]["closing_date"] == "2027-02-26"
    )
    b = parse_birac(
        '<a href="cfp_view.php?id=1&amp;scheme_type=4" target="_blank">CALL ...</a><br><small>Opens on 01st October 2026</small><small>Last Date of Submission 31-Oct-2026</small></td>'
    )
    assert b[0]["closing_date"] == "2026-10-31" and b[0]["url"].endswith(
        "id=1&scheme_type=4"
    )

    # New Indian public & philanthropic agencies
    assert parse_date("close date March 3, 2026; awards 15 June 2026") == "2026-03-03"
    assert (
        parse_date(DEADLINE.search("Deadline: Dec. 15, 2026.").group(0)) == "2026-12-15"
    )
    assert DEADLINE.search("Funding up to $100,000, starting 1 January 2027.") is None
    assert DEADLINE.search("Working group to meet 15 January 2027.") is None
    assert "Health & medicine" not in area(
        "Human developmental biology", "Open / any discipline"
    )
    assert "Energy, climate & environment" not in area(
        "Genomic Variant Interactions With Environment", "Health & medicine"
    )
    assert _is_legacy_tls_host("https://api.grants.gov/v1/api/search2") is False
    dhr = parse_dhr(
        '<!-- <a href="https://schemes.dhr.gov.in/uploads/advertisement/old_21-22.pdf">Call for GIA 21-22</a> -->'
        '<a href="https://schemes.dhr.gov.in/uploads/advertisement/ext_24-12-2026.pdf">Extension of the Last Date for HRD Fellowships 2026-27</a>'
        '<a href="https://schemes.dhr.gov.in/uploads/advertisement/ner_2026.pdf">Call for North Eastern Region Fellowships 2026-27</a>'
        '<a href="https://schemes.dhr.gov.in/uploads/advertisement/result_2026.pdf">Declaration of Result for Call 2026</a>'
    )
    assert (
        len(dhr) == 1
        and dhr[0]["closing_date"] == "2026-12-24"
        and dhr[0]["deadline_note"] == "Extended"
    )
    odst = parse_onlinedst(
        "onlinedst <div>Proposals invited Throughout the Year</div><table><tr><td>S.No.</td><td>Programme or Scheme</td><td>Division</td></tr><tr><td>1.</td><td>DST DFG joint call on IRTG</td><td>ICD</td></tr></table>"
        "<div>Proposals invited against Calls</div><table><tr><td>S.No.</td><td>Programme or Scheme</td><td>Division</td></tr><tr><td>1.</td><td>Dated Call Without Date Yet</td><td>SERB</td></tr></table>"
    )
    assert len(odst) == 2 and odst[0]["rolling"] is True and not odst[1].get("rolling")
    brns = parse_brns(
        json.dumps(
            {
                "index": 'brns <ul><li><a href="content_details.php?content_id=90">Co-ordinated Research Projects(CRPs)2025 Phase-III</a><p>Posted December 03, 2025</p></li><li><a href="content_details.php?content_id=69">Call for Coordinated Research Projects (CRPs)-2026</a><p>Last date for submission: August 31, 2026</p></li></ul>',
                "details": {
                    "content_details.php?content_id=90": "Announced on : December 03, 2025 Last Date of submission: March 03, 2026"
                },
            }
        )
    )
    assert (
        len(brns) == 2
        and brns[0]["opening_date"] == "2025-12-03"
        and brns[0]["closing_date"] == "2026-03-03"
        and brns[1]["closing_date"] == "2026-08-31"
    )
    assert parse_sparc("SPARC Proposal submission presently closed.") == []
    assert parse_sparc("SPARC homepage maintenance banner without any open call") == []
    assert (
        parse_sloan(
            "Sloan Foundation Open Calls <main>The Foundation does not currently have any open calls.</main>"
        )
        == []
    )
    assert (
        parse_sloan(
            'Sloan Foundation <main><h1>Open Calls</h1><a href="/grants/apply">Learn about our grant application process</a></main>'
        )
        == []
    )
    assert (
        parse_cefipra(
            json.dumps(
                {
                    "CSRP": "CEFIPRA Call for Proposal Closed. Last date was 15 January 2026."
                }
            )
        )
        == []
    )
    cef_open = parse_cefipra(
        json.dumps(
            {"CSRP": "CEFIPRA Call for Proposal (Open). Last Date: 31 December 2029."}
        )
    )
    assert (
        len(cef_open) == 1
        and cef_open[0]["closing_date"] == "2029-12-31"
        and "(2029)" in cef_open[0]["title"]
    )
    nih = parse_nih(
        json.dumps(
            {
                "oppHits": [
                    {
                        "id": "359003",
                        "number": "PAR-26-040",
                        "title": "Advancing Bioinformatics &amp; Computational Biology",
                        "openDate": "02/11/2026",
                        "closeDate": "03/05/2029",
                        "_elig_desc": "Non-domestic (non-U.S.) Entities (Foreign Organizations) are eligible to apply.",
                    },
                    {
                        "id": "359999",
                        "number": "PAR-26-999",
                        "title": "US Only Award",
                        "openDate": "02/11/2026",
                        "closeDate": "03/05/2029",
                        "_elig_desc": "Non-domestic (non-U.S.) Entities (Foreign Organizations) are not eligible to apply. Foreign components are allowed.",
                    },
                ]
            }
        )
    )
    assert (
        len(nih) == 1
        and nih[0]["opening_date"] == "2026-02-11"
        and nih[0]["closing_date"] == "2029-03-05"
        and "&amp;" not in nih[0]["title"]
    )
    csir = parse_csir(
        'csirhrdg <a href="https://srfra.csirhrdg.res.in">Apply Online for Direct-SRF (18 August-17 September, 2026)</a><a href="/x">Result of CSIR Direct SRF 2026</a>'
    )
    assert (
        len(csir) == 1
        and csir[0]["opening_date"] == "2026-08-18"
        and csir[0]["closing_date"] == "2026-09-17"
    )
    ia = parse_india_alliance(
        json.dumps(
            {
                "success": True,
                "extras": {
                    "Data": [
                        {
                            "Title": "Collaborative Grants",
                            "All_Content_Information": [
                                {
                                    "Content_Title": "Catalytic Collaborative Grants",
                                    "Content_Body": "All proposals must fall within biomedical research in India. Last date: 18 May 2026, EOD. "
                                    + "x" * 60,
                                }
                            ],
                        }
                    ]
                },
            }
        )
    )
    assert len(ia) == 1 and ia[0]["closing_date"] == "2026-05-18"
    bfi = parse_bfi(
        'Request for Proposal <div class="post_content_block"><div class="text-block-13">September 24, 2026</div><div class="post_content_heading">RFP | Catalyst</div><a href="https://example.org/rfp.pdf">Read More</a><div fs-cmsfilter-field="availability">Current</div></div><div data-w-tab="Tab 2">Archive</div>'
    )
    assert (
        len(bfi) == 1
        and bfi[0]["opening_date"] == "2026-09-24"
        and bfi[0]["rolling"] is True
    )
    ihf = parse_ihf(
        'Request for Proposals</header><div class="e-con-inner"><h2 class="elementor-heading-title">Nexa Lighthouse: Climate x Health Innovation</h2><a href="https://www.indiahealthfund.org/rfp.pdf"><span>Know More</span></a></div><div class="e-con-inner"><h2 class="elementor-heading-title">Old TB Call (CLOSED)</h2><a href="https://www.indiahealthfund.org/old"><span>Know More</span></a></div>'
    )
    assert (
        len(ihf) == 1
        and ihf[0]["url"].endswith("rfp.pdf")
        and "Nexa" in ihf[0]["title"]
    )

    # International science, single-cell & fast-grant philanthropies
    czi = parse_czi(
        json.dumps(
            [
                {
                    "date": "2026-11-01T00:00:00",
                    "title": {"rendered": "Single-Cell AI RFA"},
                    "link": "https://chanzuckerberg.com/rfa/sc/",
                    "content": {"rendered": "Deadline: December 20, 2026."},
                },
                {
                    "date": "2026-11-01T00:00:00",
                    "title": {"rendered": "2026 Community Fund"},
                    "link": "https://chanzuckerberg.com/rfa/comm/",
                    "content": {"rendered": ""},
                },
            ]
        )
    )
    assert len(czi) == 1 and czi[0]["closing_date"] == "2026-12-20"
    bh = parse_biohub(
        json.dumps(
            {
                "index": "Funding opportunities "
                '<div class="wp-block-group card-inner-content"><h3>Rare As One Network (Cycle 4)</h3><p>Patient orgs</p></div><a href="https://biohub.org/funding/rfa-rare-as-one-cycle-4/">Apply now</a>'
                '<div class="wp-block-group card-inner-content"><h3>Accelerating Cryo-ET RFA</h3><p>Academic</p></div><a href="https://biohub.org/funding/rfa-cryo-et-vitrification/">Apply now</a>',
                "details": {
                    "https://biohub.org/funding/rfa-cryo-et-vitrification/": "Open Date: October 29, 2026 8:00 am PDT Close Date: December 15, 2026 2:00 pm PST"
                },
            }
        )
    )
    assert (
        len(bh) == 1
        and bh[0]["title"] == "Accelerating Cryo-ET RFA"
        and bh[0]["opening_date"] == "2026-10-29"
        and bh[0]["closing_date"] == "2026-12-15"
        and not bh[0].get("rolling")
    )
    bw = parse_biswas(
        "Biswas Family Foundation Fast Grants Program. Applications open November 15 - December 15, 2026."
    )
    assert (
        len(bw) == 1
        and bw[0]["opening_date"] == "2026-11-15"
        and bw[0]["closing_date"] == "2026-12-15"
    )
    wl = parse_wellcome(
        json.dumps(
            {
                "index": '<script id="__NEXT_DATA__" type="application/json">'
                + json.dumps(
                    {
                        "props": {
                            "pageProps": {
                                "initialListings": [
                                    {
                                        "title": "Wellcome Discovery Awards",
                                        "url": "/research-funding/schemes/discovery",
                                        "scheme_status": "Open",
                                        "location_ref": [
                                            {
                                                "name": "Low- or middle-income country in Africa, South Asia or South-East Asia"
                                            }
                                        ],
                                        "additional_deadline_text": "Applications are accepted year-round",
                                    },
                                    {
                                        "title": "Climate Impacts Awards",
                                        "url": "/research-funding/schemes/climate",
                                        "scheme_status": "Open",
                                        "scheme_opens_for_applications": "20 January 2026",
                                        "location_ref": [
                                            {"name": "Anywhere in the world"}
                                        ],
                                    },
                                    {
                                        "title": "UK Only Award",
                                        "url": "/research-funding/schemes/uk",
                                        "scheme_status": "Open",
                                        "location_ref": [{"name": "UK"}],
                                    },
                                ]
                            }
                        }
                    }
                )
                + "</script>",
                "details": {
                    "https://wellcome.org/research-funding/schemes/climate": '<script id="__NEXT_DATA__">{"__typename":"ParagraphTimelineMilestone","milestoneDate":{"time":"2026-04-08T14:00:00+00:00"},"milestoneDateLabel":"8 April 2026","title":"Application deadline"}</script>'
                },
            }
        )
    )
    assert (
        len(wl) == 2
        and wl[0]["rolling"] is True
        and wl[1]["closing_date"] == "2026-04-08"
        and not wl[1].get("rolling")
    )
    cg = parse_coeff(
        '<main>Apply for Funding <h2>Science and Global Health R&D Fund</h2><h3>Funding for increasing vaccine impact</h3><p>Apply by 15 January 2027.</p><a href="https://coefficientgiving.org/rfp">Apply</a><h2>Farm Animal Welfare</h2><h3>Ignore</h3><a href="https://coefficientgiving.org/x">x</a></main>'
    )
    assert len(cg) == 1 and cg[0]["closing_date"] == "2027-01-15"

    # Global public health, genomics & multilateral
    gc = parse_grand_challenges(
        '<script id="__NEXT_DATA__">'
        + json.dumps(
            {
                "props": {
                    "pageProps": {
                        "initialData": {
                            "listing": {
                                "data": [
                                    {
                                        "main_title": "Keystone 2027",
                                        "url": "/challenge/k",
                                        "date": 1787076000,
                                        "date_end": 1800385200,
                                        "hidden": False,
                                    }
                                ]
                            }
                        }
                    }
                }
            }
        )
        + "</script>"
    )
    assert len(gc) == 1 and gc[0]["closing_date"] == "2027-01-19"
    gcc = parse_gcc(
        'Grand Challenges Canada <h3 class="wp-block-heading">Nexa Lighthouse</h3><p>Deadline extended. Submit by December 8, 2026.</p><a href="https://www.grandchallenges.ca/funding-opportunity-nexa-lighthouse/">View</a>'
    )
    assert (
        len(gcc) == 1
        and gcc[0]["closing_date"] == "2026-12-08"
        and gcc[0]["deadline_note"] == "Extended"
        and gcc[0]["title"] == "Nexa Lighthouse"
    )
    cepi = parse_cepi(
        "&quot;openProposals&quot;:[1,[[0,{&quot;props&quot;:[0,{&quot;title&quot;:[0,&quot;Vaccine Analytics&quot;],&quot;body&quot;:[0,&quot;Deadline for application: 31 December 2026.&quot;]}]}]]],&quot;next&quot;"
    )
    assert len(cepi) == 1 and cepi[0]["closing_date"] == "2026-12-31"
    idrc = parse_idrc(
        '<div class="views-field-title"><a href="/en/funding/global-ai-health">Global AI Health Call</a></div><div class="views-field-field-award-deadline">Deadline: January 15, 2027</div>'
    )
    assert len(idrc) == 1 and idrc[0]["closing_date"] == "2027-01-15"
    icg = parse_icgeb(
        "Open Grant Calls Closed calls Upcoming calls The new call will open in 2027, submission deadline on 30 April 2027. Impact of the CRP"
    )
    assert len(icg) == 1 and icg[0]["closing_date"] == "2027-04-30"
    embo = parse_embo(
        "EMBO Global Investigator Network. Application deadline is 1 May, 14:00 (CEST)"
    )
    assert len(embo) == 1 and embo[0]["closing_date"].endswith("-05-01")
    hfsp = parse_hfsp(
        json.dumps(
            {
                "research_grants": "Human Frontier Science Program Research Grants awards to be decided in March 2028. Initiate a Letter of Intent, 16 March, 2027, 9:00 AM (Eastern US Time), Submit a Letter of Intent, 24 March 2027.",
                "accelerator": "HFSP Accelerator Grant Submission deadline: 22 September 2026.",
                "fellowships": "HFSP Postdoctoral Fellowships (2028 Award Cycle) Letter of Intent Initiation Deadline: 4 May 2027 Letter of Intent Submission Deadline: 11 May 2027.",
            }
        )
    )
    assert (
        len(hfsp) == 3
        and hfsp[0]["closing_date"] == "2027-03-16"
        and "2027-03-24" in hfsp[0]["deadline_note"]
        and hfsp[1]["closing_date"] == "2026-09-22"
        and hfsp[2]["closing_date"] == "2027-05-04"
    )
    wleap = parse_wellcomeleap(
        json.dumps(
            {
                "programs": [
                    {
                        "title": "AMPt",
                        "link": "https://wellcomeleap.org/programs/ampt/",
                        "html": "NEW $50M PROGRAM PORTAL ACCEPTING SUBMISSIONS UNTIL 2 DECEMBER 2026 at 11:59PM ET",
                    },
                    {
                        "title": "Archive Only",
                        "link": "https://wellcomeleap.org/programs/old/",
                        "html": "No deadlines here.",
                    },
                ]
            }
        )
    )
    assert (
        len(wleap) == 1
        and wleap[0]["closing_date"] == "2026-12-02"
        and wleap[0]["total_funding"] == "$50M program budget"
    )
    sim = parse_simons(
        json.dumps(
            {
                "calls": [
                    {
                        "url": "https://www.simonsfoundation.org/funding/targeted-grants-in-mps/",
                        "html": '<h1>Targeted Grants in MPS</h1><p>The deadline is rolling.</p><section id="eligibility">PIs and co-Is may be from non-U.S. institutions.</section>',
                    },
                    {
                        "url": "https://www.simonsfoundation.org/funding/us-only/",
                        "html": '<h1>US Only Math Award</h1><p>Coming Up Application Submission Deadline — January 27, 2027 Program Area</p><section id="eligibility">Must be at an institution in the United States. Simons Foundation International boilerplate.</section>',
                    },
                    {
                        "url": "https://www.simonsfoundation.org/funding/us-only-neg/",
                        "html": '<h1>Negated Non-US Award</h1><p>Coming Up Application Submission Deadline — January 27, 2027 Program Area</p><section id="eligibility">Institutions outside the United States are not eligible to apply.</section>',
                    },
                    {
                        "url": "https://www.simonsfoundation.org/funding/ecology/",
                        "html": '<h1>Simons Collaborations in Ecology</h1><p>Under Review Coming Up Award Notification — February 1, 2027 Program Area Full Proposal Deadline April 15, 2026</p><section id="eligibility">Applications may be submitted by domestic and foreign nonprofit organizations.</section>',
                    },
                ]
            }
        )
    )
    assert (
        len(sim) == 2
        and sim[0]["rolling"] is True
        and sim[1]["closing_date"] == "2026-04-15"
    )
    fog = parse_fogarty(
        json.dumps(
            {
                "index": 'Fogarty <tr><td>December 3, 2026</td><td><a href="https://grants.nih.gov/grants/guide/pa-files/PAR-24-295.html">Emerging Global Leader Award (K43)</a></td></tr>'
                '<tr><td>January 15, 2027</td><td><a href="https://grants.nih.gov/grants/guide/pa-files/PAR-24-999.html">Other Fogarty Call</a></td></tr>',
                "grants_gov": {
                    "PAR-24-295": "https://www.grants.gov/search-results-detail/356724"
                },
            }
        )
    )
    assert (
        len(fog) == 2
        and fog[0]["closing_date"] == "2026-12-03"
        and fog[0]["url"] == "https://www.grants.gov/search-results-detail/356724"
        and fog[1]["url"] == SOURCES["FOGARTY"]["url"]
    )
    assert SOFT_404_TITLE.search("<title>404 - Page Not Found</title>") is not None
    assert SOFT_404_TITLE.search("<title>Research Grants | HFSP</title>") is None
    hz = parse_horizon(
        json.dumps(
            {
                "results": [
                    {
                        "metadata": {
                            "identifier": ["HORIZON-HLTH-2027-02-IND-02-two-stage"],
                            "title": ["Point-of-care diagnostics"],
                            "startDate": ["2026-10-29T00:00:00"],
                            "deadlineDate": [
                                "2027-02-17T17:00:00",
                                "2027-09-16T17:00:00",
                            ],
                            "status": ["31094502"],
                        }
                    },
                    {
                        "metadata": {
                            "identifier": ["HORIZON-MSCA-2027-PF-01-01"],
                            "title": ["MSCA Postdoctoral Fellowships 2027"],
                            "startDate": ["2027-04-07T00:00:00"],
                            "deadlineDate": ["2027-09-08T17:00:00"],
                            "status": ["31094501"],
                        }
                    },
                    {
                        "metadata": {
                            "identifier": ["HORIZON-MSCA-2027-COFUND-01-01"],
                            "title": ["MSCA COFUND 2027"],
                            "startDate": ["2026-12-08T00:00:00"],
                            "deadlineDate": ["2027-04-06T17:00:00"],
                            "status": ["31094501"],
                        }
                    },
                    {
                        "metadata": {
                            "identifier": ["ERC-2027-SYG"],
                            "title": ["ERC Synergy Grant"],
                            "startDate": ["2027-02-17T00:00:00"],
                            "deadlineDate": ["2027-05-11T17:00:00"],
                            "status": ["31094501"],
                        }
                    },
                    {
                        "metadata": {
                            "identifier": ["HORIZON-CL6-2027-01-BIODIV-01"],
                            "title": ["Biodiversity restoration"],
                            "startDate": ["2026-10-29T00:00:00"],
                            "deadlineDate": ["2027-04-15T17:00:00"],
                            "status": ["31094502"],
                            "typesOfAction": ["HORIZON Research and Innovation Actions"],
                        }
                    },
                    {
                        "metadata": {
                            "identifier": ["HORIZON-HLTH-2026-03-DISEASE-13"],
                            "title": ["European Partnership Cofund"],
                            "startDate": ["2026-10-29T00:00:00"],
                            "deadlineDate": ["2027-04-15T17:00:00"],
                            "status": ["31094502"],
                            "typesOfAction": ["HORIZON Programme Cofund Actions"],
                        }
                    },
                    {
                        "metadata": {
                            "identifier": ["ERC-2027-COG"],
                            "title": ["ERC Consolidator Grant"],
                            "startDate": ["2026-09-24T00:00:00"],
                            "deadlineDate": ["2027-01-12T17:00:00"],
                            "status": ["31094502"],
                        }
                    },
                ]
            }
        )
    )
    assert (
        len(hz) == 4
        and hz[0]["closing_date"] == "2027-02-17"
        and "Health & medicine" in hz[0]["areas"]
        and hz[1]["areas"] == ["Open / any discipline"]
        and "European host" in hz[1]["eligibility"]
        and hz[2]["areas"] == ["Open / any discipline"]
        and "India" in hz[2]["eligibility"]
        and hz[3]["closing_date"] == "2027-04-15"
        and "Agriculture & food" in hz[3]["areas"]
        and hz[0]["url"].endswith("horizon-hlth-2027-02-ind-02-two-stage")
    )

    # Software & industry
    rc = parse_rconsortium(
        "R Consortium Important Deadlines First Grant cycle - 2026 April 1, 2026—Grant Application period opens May 1, 2026—Grant Application period closes The Process"
    )
    assert (
        len(rc) == 1
        and rc[0]["opening_date"] == "2026-04-01"
        and rc[0]["closing_date"] == "2026-05-01"
    )
    nf = parse_numfocus(
        "NumFOCUS Small Development Grants 2026 Funding Rounds Round 1 Call for Proposals Announcement: May 02 Proposal Submission Deadline: June 6 Round 2 Call for Proposals Announcement: Sept. 19 Proposal Submission Deadline: Oct. 17"
    )
    assert (
        len(nf) == 2
        and nf[0]["closing_date"] == "2026-06-06"
        and nf[1]["closing_date"] == "2026-10-17"
    )
    icssr = parse_icssr(
        'icssr.org <a href="/announcements/senior-2026">Extension of Deadline for 2nd Call of ICSSR Senior Fellowship (30.11.2026)</a><a href="/announcements/papers">Extension for Submission of Papers to 15 December 2026</a>'
    )
    assert (
        len(icssr) == 1
        and icssr[0]["closing_date"] == "2026-11-30"
        and icssr[0]["deadline_note"] == "Extended"
    )
    amz = parse_amazon_rss(
        "<rss><channel><item><title>AWS AI CFP</title><link>https://www.amazon.science/cfp</link><pubDate>Wed, 25 Mar 2026 18:55:00 GMT</pubDate><description>Deadline: 10 May 2026.</description></item></channel></rss>"
    )
    assert (
        len(amz) == 1
        and amz[0]["opening_date"] == "2026-03-25"
        and amz[0]["closing_date"] == "2026-05-10"
    )
    gg = parse_google_ara(
        'Google Academic Research Awards 2026 global requests for proposals <a class="glue-card" href="https://research.google/programs-and-events/ai/"><span class="headline-6">AI for Health</span><p>Submit by December 20, 2026.</p></a>'
    )
    assert (
        len(gg) == 1
        and gg[0]["closing_date"] == "2026-12-20"
        and gg[0]["title"] == "Google ARA 2026: AI for Health"
    )
    ev = parse_evindia(
        "Emergent Ventures Grant Application <select><option>India</option><option>USA</option></select>"
    )
    assert len(ev) == 1 and ev[0]["rolling"] is True and "India" in ev[0]["title"]
    assert (
        parse_evindia(
            "Emergent Ventures Grant Application: This form is currently closed."
        )
        == []
    )
    os4 = parse_os4science(
        json.dumps(
            [
                {
                    "title": {"rendered": "Open Source for the Life Sciences"},
                    "link": "https://os4science.org/funding_opportunity/os4ls/",
                    "date": "2026-04-24T09:07:02",
                    "content": {
                        "rendered": "<p>$250,000 over 2 years and $1,000,000 over 2 years</p>"
                        "<ul><li>Applications open (LOI) May 11, 2026</li>"
                        "<li>Letters of intent due June 8, 2026</li>"
                        "<li>Full proposals due July 21, 2026</li></ul>"
                    },
                }
            ]
        )
    )
    assert (
        len(os4) == 1
        and os4[0]["opening_date"] == "2026-05-11"
        and os4[0]["closing_date"] == "2026-06-08"
        and "2026-07-21" in os4[0]["deadline_note"]
        and "Life sciences & biotech" in os4[0]["areas"]
        and "$250,000" in os4[0]["total_funding"]
    )
    cat = parse_catalyst(
        'Research Software Catalyst Fund <div class="track"><div class="track-head">Track 01 <span class="badge badge-open">Open</span></div>'
        '<h3>Catalyst Exploratory Fund</h3><dl class="facts"><div><dt>Award</dt><dd>up to $50,000</dd></div>'
        "<div><dt>Duration</dt><dd>3–6 months</dd></div><div><dt>Deadline</dt><dd>December 31, 2026</dd></div></dl></div>"
        '<div class="track planned"><div class="track-head">Track 02 <span class="badge badge-planned">Planned</span></div>'
        '<h3>Catalyst Impact Fund</h3><dl class="facts"><div><dt>Award</dt><dd>up to $200k</dd></div>'
        "<div><dt>Opens</dt><dd>2027</dd></div></dl></div>"
    )
    assert (
        len(cat) == 2
        and cat[0]["closing_date"] == "2026-12-31"
        and cat[0]["total_funding"] == "up to $50,000"
        and cat[1]["closing_date"] is None
        and "2027" in cat[1]["deadline_note"]
    )
    cur = parse_curioss(
        '<article class="card funding-card" data-funder="GitHub" data-deadline-sort="">'
        '<h3><a href="https://github.com/open-source/github-secure-open-source-fund">GitHub Secure Open Source Fund</a></h3>'
        '<span class="badge">Grant</span><div class="mb-3"><p><strong>$10,000 per project</strong></p>'
        "<p><strong>Deadline:</strong> Rolling; applications are considered for all program sessions</p></div>"
        "<dl><dt>Eligibility</dt><dd>Open source maintainers</dd><dt>Geography</dt><dd>Global (GitHub Sponsors-supported regions)</dd>"
        '<dt>Website</dt><dd><a href="https://github.com/open-source/github-secure-open-source-fund">link</a></dd></dl></article>'
        '<article class="card funding-card" data-funder="NSF" data-deadline-sort="2027-03-02">'
        '<h3>PESOSE</h3><dl><dt>Geography</dt><dd>USA</dd><dt>Website</dt><dd><a href="https://www.nsf.gov/x">x</a></dd></dl></article>'
        '<article class="card funding-card" data-funder="Catalyst" data-deadline-sort="2026-12-31">'
        '<h3>Catalyst Dup</h3><dl><dt>Geography</dt><dd>Global</dd><dt>Website</dt><dd><a href="https://researchsoftwarecatalyst.fund/">x</a></dd></dl></article>'
    )
    assert (
        len(cur) == 1
        and cur[0]["rolling"] is True
        and cur[0]["title"] == "GitHub Secure Open Source Fund"
        and "$10,000" in cur[0]["total_funding"]
    )
    fl = parse_flossfund(
        'FLOSS/fund $1 million a year <a href="https://dir.floss.fund/submit">Apply now</a>'
    )
    assert len(fl) == 1 and fl[0]["rolling"] is True
    fu = parse_fossunited(
        'FOSS United <a href="/grants/projects">Project Grants</a> <a href="/grants/fellowships">Fellowships</a>'
    )
    assert (
        len(fu) == 2
        and fu[0]["rolling"] is True
        and fu[1]["scheme_type"] == "Fellowship"
    )
    stf = parse_sovereigntech(
        "Sovereign Tech Fund Application Platform must exceed €50,000"
    )
    assert (
        len(stf) == 1
        and stf[0]["rolling"] is True
        and "€50,000" in stf[0]["total_funding"]
    )
    assert (
        parse_sovereigntech(
            "Sovereign Tech Fund is currently not accepting applications."
        )
        == []
    )
    nl = parse_nlnet(
        'NLnet Next deadline: January 3<sup>rd</sup> 2027 12:00 CET <select name="call"><option value="">-- Choose --</option>'
        '<option value="Restack_Fund">Restack Fund</option><option value="Open_Call">Other / open call</option></select>'
    )
    assert (
        len(nl) == 1
        and nl[0]["closing_date"] == "2027-01-03"
        and "Restack Fund" in nl[0]["deadline_note"]
    )
    hdr = "<p>Gurgaon - 122003, India</p>"
    ig = parse_igstc(
        json.dumps(
            {
                "workshop": hdr
                + "Deadlines for application twice a year: 31st January and 31st July",
                "projects": hdr
                + "Deadline for submitting First Stage Proposals: 20 May 2027",
                "pecfar": hdr,
                "sing": hdr
                + "the SING programme is currently undergoing restructuring.",
            }
        )
    )
    assert (
        [c["title"] for c in ig]
        == [
            "IGSTC Indo-German Bilateral Workshops",
            "IGSTC 2+2 Projects (Research + Industry) (2027)",
        ]
        and ig[1]["closing_date"] == "2027-05-20"
        and ig[0]["closing_date"][5:] in ("01-31", "07-31")
    )

    def tile(t, to, dl):
        return (
            f'<a class="clickable-tile" href="https://ibro.org/grant/{t[:5]}/"><h3>{t}</h3>'
            f"<b>Open to:</b> {to}<br/><b>Application start date:</b> 1 December 2026<br/>"
            f"<b>Application deadline:</b> {dl}<br/><b>Status: Open</b></a>"
        )

    ib = parse_ibro(
        tile("Rising Stars Awards", "International", "1 March 2027")
        + tile("FENS/IBRO-PERC Exchange Fellowships", "Pan-Europe", "15 April 2027")
        + tile("Collaborative Research Grants", "US/Canada", "1 March 2027")
        + tile("Travel Grants", "International", "Event dependent")
    )
    assert (
        len(ib) == 1
        and ib[0]["closing_date"] == "2027-03-01"
        and ib[0]["opening_date"] == "2026-12-01"
    )
    bmf = parse_bmf(
        json.dumps(
            {
                "Gut Microbiota International Call for Projects": "Call for Projects Diet and immunity Rules Apply "
                "Please note the submission deadline: 30 November 2026 (24:CET).",
                "Microbiota & Women's Health International Call for Projects": "the submission deadline: January15 th , 2027 (24:CET)",
            }
        )
    )
    assert [(c["title"][-4:], c["closing_date"]) for c in bmf] == [
        ("2027", "2026-11-30"),
        ("2027", "2027-01-15"),
    ]
    assert bmf[0]["deadline_note"] == "Diet and immunity"
    tbd = parse_tbd(
        "Perception Box Timeline: Oct 5, 2026 (2359 PDT): LOI closes. "
        "Feb 25, 2027 (2359 PST): Deadline for submitting Full Proposals."
    )
    assert (
        tbd[0]["closing_date"] == "2026-10-05"
        and "2027-02-25" in tbd[0]["deadline_note"]
    )

    # Indian public & global life-science grant funders
    dop = parse_dop(
        '<tr><td>Promotion of Research and Innovation in Pharma MedTech Sector (PRIP)</td><td><a href="/sites/default/files/Scheme_Guidelines_Final.pdf">Guidelines</a></td></tr>'
    )
    assert len(dop) == 1 and dop[0]["url"].endswith("Scheme_Guidelines_Final.pdf")
    uni = parse_unitaid(
        '<div class="open-proposal-list"><div class="item my-3"><h4>TB and Hepatitis C Care...</h4>'
        '<div class="item-link"><a href="https://unitaid.org/call-for-proposal/?sf_id=123">Learn more</a></div>'
        "<h5>Deadline</h5><p>Monday, 01 March 2027 at 12:00 CET</p></div></div>"
        "Previous funding opportunities <div class=\"item\"><h4>Old</h4><a href=\"https://unitaid.org/call-for-proposal/?sf_id=9\">x</a></div>"
    )
    assert len(uni) == 1 and uni[0]["closing_date"] == "2027-03-01" and uni[0]["title"] == "TB and Hepatitis C Care"
    uni2 = parse_unitaid(
        json.dumps(
            {
                "index": '<div class="open-proposal-list"><div class="item my-3"><h4>TB Care in...</h4>'
                '<div class="item-link"><a href="https://unitaid.org/call-for-proposal/?sf_id=123">Learn more</a></div>'
                "<h5>Deadline</h5><p>Monday, 01 March 2027 at 12:00 CET</p></div></div>",
                "details": {
                    "https://unitaid.org/call-for-proposal/?sf_id=123": '<h2 class="proposals-post-title">TB Care in High-Transmission Settings</h2>'
                },
            }
        )
    )
    assert len(uni2) == 1 and uni2[0]["title"] == "TB Care in High-Transmission Settings"
    gacd = parse_gacd(
        'GACD Active calls <a href="/funding/current-funding-calls/12th-call">12th</a> '
        "The 12th GACD Call NCD in Children and Young People: EC opened on 29 October 2026 and will close on 17 February 2027. "
        "The joint process call will open on 11 January 2027 and close on 14 April 2027. Would this content be useful"
    )
    assert len(gacd) == 1 and gacd[0]["opening_date"] == "2027-01-11" and gacd[0]["closing_date"] == "2027-04-14" and "2027-02-17" in gacd[0]["deadline_note"]
    psp = parse_curepsp(
        json.dumps(
            {
                "biomarker": "Biomarker Accelerator Program Now Accepting Letters of Intent | Due December 15, 2026",
                "researchers": "New Investigator Award Apply on ProposalCentral by October 15, 2026",
            }
        )
    )
    assert [c["closing_date"] for c in psp] == ["2026-12-15", "2026-10-15"] and "for-profit biotech ineligible" in psp[1]["eligibility"]
    rx = parse_runx1(
        "RUNX1 RESEARCHERS RRP-ALSF Early Career Investigator (ECI) Grant Application Deadline: Thursday, December 17, 2026 "
        "RRP-Blood Cancer UK RUNX1 Project Grant Application Deadline: Thursday, January 21, 2027"
    )
    assert len(rx) == 1 and rx[0]["closing_date"] == "2026-12-17"
    rw = parse_rainwater(
        "Rainwater Sprint to Lead Letter of Intent Submission Dates December 1, 2026 – January 11, 2027 up to $400,000 in direct costs"
    )
    assert len(rw) == 1 and rw[0]["opening_date"] == "2026-12-01" and rw[0]["closing_date"] == "2027-01-11"
    tals = parse_targetals(
        json.dumps(
            {
                "index": "Target ALS Open Funding Opportunities Industry-Led Consortia OPEN NOVEMBER 9, 2026 Recently Closed Funding Opportunities",
                "details": {
                    "https://targetals.org/grants/industry-led-consortia/": "<h1>Industry-Led Consortia</h1> January 18 2027 Letter of Intent (LOI) Submission Deadline April 5 2027 Full Proposal Submission Deadline",
                    "https://targetals.org/grants/in-vivo-target-validation/": "<h1>In Vivo Target Validation</h1> This is an in-kind grant. January 18 2027 Submission Deadline",
                },
            }
        )
    )
    assert len(tals) == 1 and tals[0]["opening_date"] == "2026-11-09" and tals[0]["closing_date"] == "2027-01-18" and "2027-04-05" in tals[0]["deadline_note"] and "biotech/pharma" in tals[0]["eligibility"]
    ffb = parse_ffb(
        'Foundation Fighting Blindness Timetable of Application Deadlines <table>'
        '<tr><td>Award</td><td>LOI Deadline</td><td>Application Deadline</td></tr>'
        '<tr><td><a href="../../../career-development-program-cda">Career Development Award</a></td><td>Not Required</td><td>1/28/2027</td></tr>'
        '<tr><td><a href="../../../individual-investigator-research-award">Individual Investigator Research Award</a></td><td>10/8/2026</td><td>2/25/2027</td></tr>'
        '<tr><td><a href="../../../postdoctoral">Postdoctoral Fellowship Award</a></td><td>10/8/2026</td><td>2/25/2027</td></tr></table>'
    )
    assert [(c["title"], c["closing_date"]) for c in ffb] == [
        ("FFB Career Development Award", "2027-01-28"),
        ("FFB Individual Investigator Research Award", "2026-10-08"),
    ]
    assert parse_curealz("CureAlz proposals are accepted on a rolling basis.")[0]["rolling"] is True
    aos = parse_aos("Kessel Fellowships Applications will open on 1 December and close on 31 January 2027 at 11:59pm ET")
    assert len(aos) == 1 and aos[0]["opening_date"] == "2026-12-01" and aos[0]["closing_date"] == "2027-01-31" and "exempt" in aos[0]["eligibility"]
    mbz = parse_mbzfund("Mohamed bin Zayed January Window Opens 04/01/27 Closes 31/01/27 May Window Opens 01/05/27 Closes 31/05/27")
    assert [(c["opening_date"], c["closing_date"]) for c in mbz] == [("2027-01-04", "2027-01-31"), ("2027-05-01", "2027-05-31")]
    isn = parse_isneph("ISN Clinical Research submit by March 1 round on May 1")
    assert len(isn) == 1 and isn[0]["closing_date"].endswith("-03-01") and isn[0]["duration"] == "12–36 months"
    pan = parse_panthera("Small Cat Action Fund The Letter of Interest round for 2027 will be open from February 15 through March 15, 2027.")
    assert len(pan) == 1 and pan[0]["opening_date"] == "2027-02-15" and pan[0]["closing_date"] == "2027-03-15"
    mk = parse_markfoundation(
        json.dumps(
            {
                "endeavor": "Endeavor portal will next open in early January 2027 for submissions.",
                "emerging": "Emerging Leader Letters of Intent must be submitted no later than 5 PM ET on April 30, 2026.",
                "aspire_rfps": {
                    "https://themarkfoundation.org/tbxt-rfp/": "<h1>TBXT ASPIRE Awards: Request for Proposals</h1> October 26, 2026: Applicant portal opens December 10, 2026: Concept letters due by 5pm ET"
                },
            }
        )
    )
    assert len(mk) == 3 and mk[0]["closing_date"] is None and mk[1]["closing_date"] == "2026-04-30" and mk[2]["closing_date"] == "2026-12-10"
    oc = parse_ocra(
        "Ovarian Cancer Research Alliance OCRA's 2027 Grant Cycle Does not include AI Accelerator Grant. "
        "Letter of Intent (LOI) Opens Wednesday, February 25, 2026 Passed Letter of Intent (LOI) Due Wednesday, March 25, 2026"
    )
    assert len(oc) == 1 and oc[0]["opening_date"] == "2026-02-25" and oc[0]["closing_date"] == "2026-03-25"
    wcr = parse_wcr("Worldwide Cancer Research Our 2027 Grant Round will open early next year Stay up to date about our 2027 Grant Round.")
    assert len(wcr) == 1 and wcr[0]["closing_date"] is None and "Stay up to date" not in wcr[0]["deadline_note"]
    assert parse_wcrf(json.dumps({"Regular Grant Programme (IIG & Pilot Grants)": "Timelines Applications have now closed."})) == []
    assert parse_cgc("Cancer Grand Challenges There are currently no challenges open for applications.") == []
    ash = parse_ash("Global Research Award 2027 Letters of Intent Submission Available March 1, 2026 2027 Letter of Intent Deadline August 31, 2026")
    assert len(ash) == 1 and ash[0]["opening_date"] == "2026-03-01" and ash[0]["closing_date"] == "2026-08-31" and ash[0]["duration"] == "6 months–3 years"
    led = parse_leducq(
        "Application Timetable 2026-2027 International Networks of Excellence Letter of Intent (LOI) Deadline Wednesday, September 2, 2026 Full Application Deadline Friday, February 12, 2027"
    )
    assert len(led) == 1 and led[0]["closing_date"] == "2026-09-02" and "2027-02-12" in led[0]["deadline_note"]
    asf = parse_asf(
        json.dumps(
            {
                "Profound Autism Pilot Grants": "Autism Science Foundation RFA to be released: November 10, 2025 Applications Due: March 2, 2026",
                "Suzanne Wright Memorial Research Accelerator Grants": "Autism Science Foundation RFA released: April 21, 2026 Applications Due: July 6, 2026",
            }
        )
    )
    assert [c["closing_date"] for c in asf] == ["2026-03-02", "2026-07-06"] and "IRB" in asf[1]["duration"]
    assert parse_escmid("ESCMID Research Grants Individual Research Grants 2027 Call is closed") == []
    assert parse_gfi("Good Food Institute Current opportunities Our Research Grant Program is not currently accepting submissions Recent opportunities") == []
    imp = parse_impetus("Impetus Grants We're raising $15M. Once commitments reach $15M, we'll open applications.")
    assert len(imp) == 1 and imp[0]["closing_date"] is None
    assert parse_bgci('Global Botanic Garden Fund <section class="section-topic">Member Grants are now closed for 2026.</section>') == []
    bgci_open = parse_bgci(
        'Global Botanic Garden Fund <section class="section-topic">Member Grants are now closed for 2026.</section>'
        '<section class="section-topic">International Day of Education Grants deadline 15 February 2028.</section>'
    )
    assert len(bgci_open) == 1 and bgci_open[0]["closing_date"] == "2028-02-15"
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
