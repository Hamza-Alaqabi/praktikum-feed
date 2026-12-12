"""Daily internship feed from the Bundesagentur fuer Arbeit Jobsuche API.

Collects NEW Praktikum ads in Germany for a fixed keyword list and writes:
  data/days/YYYY-MM-DD.json   ads first seen that day (newest first), last 14 days kept
  data/ads/<refnr>.md         full ad text, deleted after 30 days
  data/seen.json              every refnr ever reported (refnr -> first seen date)
  data/last_run.json          run summary

Only dependency: requests.
"""
from __future__ import annotations

import base64
import html
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

BASE = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
SEARCH_PATHS = ["/pc/v4/jobs", "/pc/v6/jobs"]  # v4 first as specified, v6 as fallback
DETAIL_PATH = "/pc/v4/jobdetails/"
WEB_DETAIL = "https://www.arbeitsagentur.de/jobsuche/jobdetail/"
HEADERS = {
    "X-API-Key": "jobboerse-jobsuche",
    "User-Agent": "praktikum-feed/1.0 (daily internship digest; github.com)",
    "Accept": "application/json",
}

KEYWORDS = [
    "Wirtschaftsingenieurwesen", "Wirtschaftsingenieur", "Pflichtpraktikum", "Praxissemester",
    "Industrial Engineering", "Produktion", "Produktionsplanung", "Arbeitsvorbereitung",
    "Fertigungsplanung", "Prozessoptimierung", "Lean", "KVP", "Operational Excellence",
    "Qualitätsmanagement", "Qualitätssicherung", "Logistik", "Supply Chain", "Einkauf",
    "Fabrikplanung", "Digitalisierung Produktion",
]

PAGE_SIZE = 50
MAX_PAGES = 40
DAYS_TO_KEEP = 14
ADS_TO_KEEP_DAYS = 30
MIN_GAP = 1.0      # seconds between requests
TIMEOUT = 30
RETRIES = 3

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DAYS_DIR = DATA / "days"
ADS_DIR = DATA / "ads"


# --------------------------------------------------------------------------- time
def berlin_now() -> datetime:
    """Current Berlin time without needing a tz database (EU DST rule)."""
    now = datetime.now(timezone.utc)

    def last_sunday(year: int, month: int) -> datetime:
        d = datetime(year, month, 31 if month in (3, 10) else 30, 1, tzinfo=timezone.utc)
        return d - timedelta(days=(d.weekday() + 1) % 7)

    start, end = last_sunday(now.year, 3), last_sunday(now.year, 10)
    offset = 2 if start <= now < end else 1
    return now.astimezone(timezone(timedelta(hours=offset)))


# --------------------------------------------------------------------------- http
class Client:
    def __init__(self) -> None:
        self.s = requests.Session()
        self.s.headers.update(HEADERS)
        self._last = 0.0

    def get(self, url: str, params: dict | None = None, accept: str | None = None) -> requests.Response:
        """GET one request at a time, >= MIN_GAP apart, with up to RETRIES retries.
        Returns the final response (may be non-200). Raises on repeated network errors."""
        headers = {"Accept": accept} if accept else None
        last_exc: Exception | None = None
        for attempt in range(RETRIES + 1):
            wait = self._last + MIN_GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                r = self.s.get(url, params=params, headers=headers, timeout=TIMEOUT)
                self._last = time.monotonic()
            except requests.RequestException as e:
                self._last = time.monotonic()
                last_exc = e
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < RETRIES:
                time.sleep(3 * (attempt + 1))
                continue
            return r
        raise RuntimeError(f"network error after {RETRIES} retries: {last_exc}")


# --------------------------------------------------------------------------- search
def search_keyword(c: Client, kw: str, state: dict, errors: list) -> list[dict] | None:
    """All results for one keyword, or None if the search failed."""
    paths = [state["search_path"]] if state.get("search_path") else SEARCH_PATHS
    for path in paths:
        results: list[dict] = []
        ok = True
        for page in range(1, MAX_PAGES + 1):
            params = {"angebotsart": 34, "veroeffentlichtseit": 7, "was": kw,
                      "size": PAGE_SIZE, "page": page}
            try:
                r = c.get(BASE + path, params=params)
            except RuntimeError as e:
                errors.append(f"search '{kw}' {path} page {page}: {e}")
                ok = False
                break
            if r.status_code != 200:
                if page == 1:
                    ok = False
                    if path == paths[-1]:
                        errors.append(f"search '{kw}' {path}: HTTP {r.status_code}")
                else:
                    errors.append(f"search '{kw}' {path} page {page}: HTTP {r.status_code}")
                break
            data = r.json()
            items = data.get("ergebnisliste") or data.get("stellenangebote") or []
            results.extend(items)
            total = data.get("maxErgebnisse") or 0
            if len(items) < PAGE_SIZE or page * PAGE_SIZE >= int(total):
                break
        if ok:
            state["search_path"] = path
            return results
    return None


# --------------------------------------------------------------------------- filter
INTEREST = re.compile(
    r"praktik|praxissemester|wirtschaftsing|industrial eng|produktion|fertigung|arbeitsvorbereitung|"
    r"prozess|lean|\bkvp\b|operational excellence|qualität|qualitaet|quality|logistik|logistics|"
    r"supply chain|einkauf|procurement|purchasing|fabrikplanung|materialwirtschaft", re.I)
OTHER_FIELD = re.compile(
    r"marketing|vertrieb|\bsales\b|\bpersonal\b|personalwesen|personalabteilung|human resources|"
    r"\bhr\b|recruiting|finanz|finance|controlling|buchhaltung|accounting|rechnungswesen|"
    r"softwareentwickl|software develop|software engineer|informatik|design|\blabor", re.I)


NOT_INTERNSHIP = re.compile(
    r"aushilfe|ferienjob|minijob|studentenjob|studentische|freiwillig|\bfsj\b|\bkoch\b|köchin|"
    r"zusteller|fahrer|lagerlogistiker|lagerhelfer|helfer", re.I)


def drop_reason(title: str) -> str | None:
    """Return why an ad is dropped, or None to keep it. Conservative: unsure -> keep."""
    t = title.lower()
    has_prakt = "praktik" in t or "praxissemester" in t or "internship" in t or "intern " in t
    if "schülerpraktikum" in t or "schuelerpraktikum" in t or "schulpraktikum" in t:
        return "Schülerpraktikum"
    if re.search(r"\bausbildung|\bazubi", t):
        return "Ausbildung"
    if re.search(r"duales? stud|dualer stud|duale[rs]? student", t):
        return "duales Studium"
    if ("werkstudent" in t or "working student" in t) and not has_prakt:
        return "Werkstudent"
    if re.search(r"abschlussarbeit|bachelorarbeit|masterarbeit|\bthesis|bachelorand|masterand|diplomand",
                 t) and not has_prakt:
        return "Abschlussarbeit"
    if "trainee" in t and not has_prakt:
        return "Trainee"
    # The Praktikum/Trainee category also contains plain jobs; drop them only
    # when the title has no internship word at all.
    if not has_prakt and NOT_INTERNSHIP.search(t):
        return "not an internship: " + NOT_INTERNSHIP.search(t).group(0)
    if OTHER_FIELD.search(t):
        # Mixed titles like "Praktikum Einkauf & Vertrieb" stay in.
        stripped = re.sub(r"praktik\w*|praxissemester|pflicht\w*", "", t)
        if not INTEREST.search(stripped):
            return "other field: " + OTHER_FIELD.search(t).group(0)
    return None


# --------------------------------------------------------------------------- details
def find_key(obj, keys: tuple[str, ...]):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, str) and len(v) > 50:
                return v
            found = find_key(v, keys)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = find_key(v, keys)
            if found:
                return found
    return None


DESC_KEYS = ("stellenangebotsBeschreibung", "stellenbeschreibung", "beschreibung")


def fetch_text(c: Client, refnr: str, errors: list) -> tuple[str | None, dict]:
    """Full ad text plus the detail record (may be empty)."""
    enc = base64.b64encode(refnr.encode("utf-8")).decode("ascii")
    try:
        r = c.get(BASE + DETAIL_PATH + enc)
        if r.status_code == 200:
            d = r.json()
            text = find_key(d, DESC_KEYS)
            if text:
                return text, d
    except (RuntimeError, ValueError) as e:
        errors.append(f"detail {refnr}: {e}")
    # Fallback: the public web page (state embedded as JSON, if present)
    try:
        r = c.get(WEB_DETAIL + refnr, accept="text/html")
        if r.status_code == 200:
            m = re.search(r'<script[^>]*id="ng-state"[^>]*>(.*?)</script>', r.text, re.S)
            if m:
                text = find_key(json.loads(m.group(1)), DESC_KEYS)
                if text:
                    return text, {}
    except (RuntimeError, ValueError) as e:
        errors.append(f"web detail {refnr}: {e}")
    return None, {}


def clean_text(s: str) -> str:
    s = html.unescape(s)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


# --------------------------------------------------------------------------- records
def location(item: dict) -> tuple[str, str]:
    locs = item.get("stellenlokationen") or []
    adr = (locs[0].get("adresse") if locs else None) or item.get("arbeitsort") or {}
    return adr.get("ort", "") or "", adr.get("plz", "") or ""


def clean_url(u: str | None) -> str | None:
    """Employer link: None if it only points back to the Arbeitsagentur; add https:// if missing."""
    if not u or not u.strip():
        return None
    u = u.strip()
    if not re.match(r"https?://", u, re.I):
        u = "https://" + u
    if re.match(r"https?://([^/]*\.)?arbeitsagentur\.de(/|$)", u, re.I):
        return None
    return u


def to_record(item: dict, detail: dict) -> dict:
    refnr = item.get("referenznummer") or item.get("refnr")
    city, plz = location(item)
    start = (item.get("eintrittszeitraum") or {}).get("von") or item.get("eintrittsdatum") \
        or (detail.get("eintrittszeitraum") or {}).get("von") or detail.get("eintrittsdatum")
    published = item.get("datumErsteVeroeffentlichung") \
        or (item.get("veroeffentlichungszeitraum") or {}).get("von") \
        or item.get("aktuelleVeroeffentlichungsdatum") or ""
    ext = clean_url(item.get("externeURL") or detail.get("externeURL")
                    or detail.get("allianzpartnerUrl"))
    return {
        "refnr": refnr,
        "title": item.get("stellenangebotsTitel") or item.get("titel") or "",
        "employer": item.get("firma") or item.get("arbeitgeber") or "",
        "city": city,
        "postal_code": plz,
        "published": published,
        "start": start,
        "url": WEB_DETAIL + refnr,
        "external_url": ext,
        "text_file": None,
        "text_missing": True,
    }


def safe_name(refnr: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", refnr)


def write_ad_md(rec: dict, text: str) -> str:
    name = safe_name(rec["refnr"]) + ".md"
    lines = [
        f"# {rec['title']}", "",
        f"- Employer: {rec['employer']}",
        f"- Location: {rec['postal_code']} {rec['city']}".rstrip(),
        f"- Published: {rec['published']}",
        f"- Start: {rec['start'] or 'n/a'}",
        f"- Ad: {rec['url']}",
    ]
    if rec.get("external_url"):
        lines.append(f"- Employer page: {rec['external_url']}")
    lines += ["", "---", "", text, ""]
    (ADS_DIR / name).write_text("\n".join(lines), encoding="utf-8")
    return f"ads/{name}"


# --------------------------------------------------------------------------- io
def load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def save_json(p: Path, obj) -> None:
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def cleanup(today: date, seen: dict) -> None:
    for f in DAYS_DIR.glob("*.json"):
        try:
            d = date.fromisoformat(f.stem)
        except ValueError:
            continue
        if (today - d).days >= DAYS_TO_KEEP:
            f.unlink()
    for f in ADS_DIR.glob("*.md"):
        first = None
        for refnr, info in seen.items():
            if safe_name(refnr) + ".md" == f.name:
                first = info.get("first_seen") if isinstance(info, dict) else info
                break
        if first and (today - date.fromisoformat(first)).days > ADS_TO_KEEP_DAYS:
            f.unlink()


# --------------------------------------------------------------------------- main
def main() -> int:
    DAYS_DIR.mkdir(parents=True, exist_ok=True)
    ADS_DIR.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc)
    today = berlin_now().date()
    seen: dict = load_json(DATA / "seen.json", {})
    errors: list[str] = []
    state: dict = {}
    c = Client()

    per_kw: dict[str, dict] = {}
    merged: dict[str, dict] = {}
    failed = 0
    for kw in KEYWORDS:
        res = search_keyword(c, kw, state, errors)
        if res is None:
            failed += 1
            per_kw[kw] = {"results": None, "kept_after_filter": 0, "error": True}
            continue
        kept = 0
        for item in res:
            refnr = item.get("referenznummer") or item.get("refnr")
            if not refnr:
                continue
            if drop_reason(item.get("stellenangebotsTitel") or item.get("titel") or "") is None:
                kept += 1
            merged.setdefault(refnr, item)
        per_kw[kw] = {"results": len(res), "kept_after_filter": kept}
        print(f"{kw:28s} {len(res):4d} results, {kept:4d} pass title filter", flush=True)

    dropped: dict[str, int] = {}
    new_items = []
    for refnr, item in merged.items():
        reason = drop_reason(item.get("stellenangebotsTitel") or item.get("titel") or "")
        if reason:
            key = reason.split(":")[0]
            dropped[key] = dropped.get(key, 0) + 1
            continue
        if refnr in seen:
            continue
        new_items.append(item)

    print(f"\nUnique ads: {len(merged)}, dropped by title: {sum(dropped.values())}, "
          f"new (not seen before): {len(new_items)}. Fetching ad texts...", flush=True)

    new_records = []
    for i, item in enumerate(new_items, 1):
        refnr = item.get("referenznummer") or item.get("refnr")
        text, detail = fetch_text(c, refnr, errors)
        rec = to_record(item, detail)
        if text:
            rec["text_file"] = write_ad_md(rec, clean_text(text))
            rec["text_missing"] = False
        new_records.append(rec)
        seen[refnr] = {"first_seen": today.isoformat()}
        if i % 25 == 0:
            print(f"  {i}/{len(new_items)} texts", flush=True)

    day_file = DAYS_DIR / f"{today.isoformat()}.json"
    existing = load_json(day_file, [])
    known = {r["refnr"] for r in existing}
    day_ads = existing + [r for r in new_records if r["refnr"] not in known]
    day_ads.sort(key=lambda r: (r.get("published") or "", r["refnr"]), reverse=True)
    if day_ads:
        save_json(day_file, day_ads)
    save_json(DATA / "seen.json", dict(sorted(seen.items())))
    cleanup(today, seen)

    summary = {
        "run_started_utc": started.isoformat(timespec="seconds"),
        "run_finished_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "day": today.isoformat(),
        "search_endpoint": state.get("search_path"),
        "results_per_keyword": per_kw,
        "unique_ads_found": len(merged),
        "dropped_by_title": dropped,
        "new_ads_kept": len(new_records),
        "new_ads_text_missing": sum(1 for r in new_records if r["text_missing"]),
        "errors": errors[:200],
    }
    save_json(DATA / "last_run.json", summary)
    print(f"\nKept {len(new_records)} new ads -> {day_file.relative_to(ROOT)}; errors: {len(errors)}")
    if failed == len(KEYWORDS):
        print("ERROR: every search failed (API unreachable or blocked).", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
