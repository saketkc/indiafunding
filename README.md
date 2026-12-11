# indiafunding

A funding calls tracker for science in India (focused on biology).

[RSS feed](http://saket-choudhary.me/indiafunding/feed.xml) | [Website](http://saket-choudhary.me/indiafunding)


## Running locally

```bash
python3 -m http.server          # view at http://localhost:8000
python3 scripts/scrape.py       # refresh agency calls now
python3 scripts/scrape.py --selftest
python3 scripts/make_feed.py             # rebuild feed.xml (RSS) after any data change
python3 scripts/check_links.py --active   # links on open calls that do not answer 200
```

