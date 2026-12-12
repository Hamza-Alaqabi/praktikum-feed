# praktikum-feed

A daily feed of **new internship ads** (Praktikum, Pflichtpraktikum, Praxissemester) in Germany,
collected from the Bundesagentur für Arbeit job board (Jobsuche API).

A GitHub Actions workflow runs every day at 03:15 UTC (04:15 / 05:15 Berlin time),
searches 20 keywords around industrial engineering, production, quality, logistics and purchasing,
removes duplicates and clearly unrelated ads, and commits the results.

## Files

| Path | Content |
|---|---|
| `data/days/YYYY-MM-DD.json` | Ads first seen on that day, newest first. Last 14 days. |
| `data/ads/<refnr>.md` | Full ad text, one file per ad. Kept 30 days. |
| `data/seen.json` | Every reported ad number, so no ad is reported twice. |
| `data/last_run.json` | Time of the last run, results per keyword, ads kept, errors. |

Each ad in a day file has: `refnr`, `title`, `employer`, `city`, `postal_code`, `published`,
`start`, `url`, `external_url`, `text_file`, `text_missing`.

## Run it yourself

```
pip install -r requirements.txt
python feed.py
```

Or open the **Actions** tab → *Daily internship feed* → **Run workflow**.

Data source: Bundesagentur für Arbeit (unofficial API documentation: github.com/bundesAPI/jobsuche-api).
