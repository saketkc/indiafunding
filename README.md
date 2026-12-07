# indiafunding

A funding calls tracker for science in India (focused on biology)

[RSS feed](http://saket-choudhary.me/indiafunding/feed.xml) | [Website](http://saket-choudhary.me/indiafunding)

- `data/scraped.json`: calls fetched daily at 07:00 IST from **45** Indian public (ANRF, ICMR, DBT, DST, OnlineDST e-PMS, BIRAC, DHR, CSIR, ICSSR, DAE-BRNS, MoE SPARC), Indian/joint philanthropic (India Alliance, BFI-BIOME, India Health Fund), international philanthropic (CZI, Biohub, Biswas Fast Grants, Emergent Ventures India, Wellcome, Wellcome Leap, Gates Grand Challenges, Coefficient Giving, Sloan, Simons, CEPI, GCC), bilateral/multilateral (CEFIPRA, EMBO, HFSP, ICGEB, IDRC, NIH Fogarty, NIH Grants.gov foreign-eligible, EU Horizon Europe + ERC Synergy), open-source software (R Consortium, NumFOCUS, Open Source for Science Fund, Research Software Catalyst Fund, CURIOSS global-only, FLOSS/fund, FOSS United, Sovereign Tech Fund, NLnet) and industry (Amazon, Google) sources by `.github/workflows/scrape.yml`.

```bash
python3 -m http.server          # view at http://localhost:8000
python3 scripts/scrape.py       # refresh agency calls now
python3 scripts/scrape.py --selftest
python3 scripts/make_feed.py             # rebuild feed.xml (RSS) after any data change
python3 scripts/check_links.py --active   # links on open calls that do not answer 200
```

