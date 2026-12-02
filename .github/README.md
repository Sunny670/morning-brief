# Morning Brief

A news app for the morning: Kenya, Africa and world news, business first, with shilling, oil, gold
and S&P 500 prices, Nairobi weather, and a read-aloud bulletin that uses the phone's own voices.

- `build_news.py` collects the RSS feeds, market prices (Yahoo Finance) and weather (Open-Meteo).
  Python standard library only.
- `page_template.html` is the page; `web/` holds the app icon, manifest and offline worker.
- `.github/workflows/build.yml` runs the build five times a day and publishes the result to the
  `gh-pages` branch, which GitHub Pages serves.

To install it on a phone, open the Pages address in Chrome (Android) or Safari (iPhone) and choose
"Add to Home Screen" / "Install app".

Headlines link to the original publishers; their content belongs to them.
