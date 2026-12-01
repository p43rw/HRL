import json
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

RSS_URL = "https://www.contestcalendar.com/calendar.rss"
OUTPUT_FILE = Path("contest-cache.json")
REQUEST_DELAY_SECONDS = 0.5

HEADERS = {
    "User-Agent": "HamRadioContestCacheBot/1.0 (personal-use)"
}

MULTILINE_KEYS = {"classes", "max_power", "qso_points"}

MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4,
    "may": 5, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Pattern A: "0100Z-0159Z, Dec 1"
SAME_DAY_RE = re.compile(
    r"^(?P<sh>\d{2})(?P<sm>\d{2})Z-(?P<eh>\d{2})(?P<em>\d{2})Z,\s*(?P<mon>[A-Za-z]{3})\s+(?P<day>\d{1,2})$"
)

# Pattern B: "0000Z, Dec 5 to 2359Z, Dec 6"
SPAN_RE = re.compile(
    r"^(?P<sh>\d{2})(?P<sm>\d{2})Z,\s*(?P<smon>[A-Za-z]{3})\s+(?P<sday>\d{1,2})\s+to\s+"
    r"(?P<eh>\d{2})(?P<em>\d{2})Z,\s*(?P<emon>[A-Za-z]{3})\s+(?P<eday>\d{1,2})$"
)


def resolve_year(month: int, reference_dt: datetime) -> int:
    """Infer the calendar year for a month relative to the RSS feed build date."""
    year = reference_dt.year
    if month < reference_dt.month - 6:
        year += 1
    elif month > reference_dt.month + 6:
        year -= 1
    return year


def build_utc_dt(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    """Construct a UTC datetime, safely handling 2400Z as 00:00Z next day."""
    if hour == 24 and minute == 0:
        return datetime(year, month, day, 0, 0, tzinfo=timezone.utc) + timedelta(days=1)
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def format_iso_utc(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_schedule_summary(
    summary: str, reference_dt: datetime
) -> dict[str, Any]:
    """Parse WA7BNM schedule_summary into ISO-8601 UTC start/end timestamps."""
    segments = [seg.strip() for seg in re.split(r"\s+and\s+", summary.strip()) if seg.strip()]
    sessions: list[dict[str, str]] = []

    for segment in segments:
        same_day_match = SAME_DAY_RE.match(segment)
        if same_day_match:
            g = same_day_match.groupdict()
            mon = MONTH_MAP.get(g["mon"].lower())
            if not mon:
                continue

            year = resolve_year(mon, reference_dt)
            day = int(g["day"])
            start_dt = build_utc_dt(year, mon, day, int(g["sh"]), int(g["sm"]))
            end_dt = build_utc_dt(year, mon, day, int(g["eh"]), int(g["em"]))

            if end_dt < start_dt:
                end_dt += timedelta(days=1)

            sessions.append(
                {
                    "start_utc": format_iso_utc(start_dt),
                    "end_utc": format_iso_utc(end_dt),
                }
            )
            continue

        span_match = SPAN_RE.match(segment)
        if span_match:
            g = span_match.groupdict()
            smon = MONTH_MAP.get(g["smon"].lower())
            emon = MONTH_MAP.get(g["emon"].lower())
            if not smon or not emon:
                continue

            syear = resolve_year(smon, reference_dt)
            eyear = resolve_year(emon, reference_dt)
            start_dt = build_utc_dt(syear, smon, int(g["sday"]), int(g["sh"]), int(g["sm"]))
            end_dt = build_utc_dt(eyear, emon, int(g["eday"]), int(g["eh"]), int(g["em"]))

            if end_dt < start_dt:
                end_dt = end_dt.replace(year=end_dt.year + 1)

            sessions.append(
                {
                    "start_utc": format_iso_utc(start_dt),
                    "end_utc": format_iso_utc(end_dt),
                }
            )

    if not sessions:
        return {"start_utc": None, "end_utc": None, "sessions": []}

    return {
        "start_utc": sessions[0]["start_utc"],
        "end_utc": sessions[-1]["end_utc"],
        "sessions": sessions,
    }


def fetch_rss_feed(
    session: requests.Session, url: str
) -> tuple[datetime, list[dict[str, str]]]:
    """Fetch RSS items along with the feed's reference UTC build timestamp."""
    response = session.get(url, timeout=15)
    response.raise_for_status()

    root = ET.fromstring(response.content)

    last_build_raw = (root.findtext("./channel/lastBuildDate") or "").strip()
    try:
        reference_dt = parsedate_to_datetime(last_build_raw).astimezone(timezone.utc)
    except (TypeError, ValueError):
        reference_dt = datetime.now(timezone.utc)

    items: list[dict[str, str]] = []
    for item in root.findall("./channel/item"):
        link = (item.findtext("link") or "").strip()
        if not link:
            continue

        items.append(
            {
                "title": (item.findtext("title") or "").strip(),
                "link": link,
                "schedule_summary": (item.findtext("description") or "").strip(),
                "guid": (item.findtext("guid") or "").strip(),
            }
        )

    return reference_dt, items


def normalize_key(raw_key: str) -> str:
    """Convert 'Upload log at:' -> 'upload_log_at'."""
    cleaned = raw_key.strip().rstrip(":").lower()
    return "_".join(cleaned.split())


def scrape_contest_table(session: requests.Session, url: str) -> dict[str, Any]:
    """Parse all rows from the #main contest table on a WA7BNM detail page."""
    response = session.get(url, timeout=15)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    table = soup.select_one("#main table")
    if not table:
        return {}

    parsed: dict[str, Any] = {}
    links: dict[str, str] = {}

    for row in table.find_all("tr", recursive=False) or table.find_all("tr"):
        cells = row.find_all(["td", "th"], recursive=False)
        if not cells:
            continue

        if len(cells) == 1 and cells[0].get("colspan") == "3":
            banner_text = " ".join(cells[0].get_text(" ", strip=True).split())
            if banner_text:
                parsed["banner"] = banner_text
            continue

        if len(cells) >= 3:
            label_cell, value_cell = cells[1], cells[2]
        elif len(cells) == 2:
            label_cell, value_cell = cells[0], cells[1]
        else:
            continue

        raw_label = label_cell.get_text(" ", strip=True)
        if not raw_label or raw_label == "\xa0" or not raw_label.endswith(":"):
            continue

        key = normalize_key(raw_label)

        for br in value_cell.find_all("br"):
            br.replace_with("\n")

        lines = [
            " ".join(line.split())
            for line in value_cell.get_text().splitlines()
            if line.strip()
        ]

        if not lines or (len(lines) == 1 and lines[0].lower() == "(none)"):
            parsed[key] = None
        elif key in MULTILINE_KEYS or len(lines) > 1:
            parsed[key] = lines
        else:
            parsed[key] = lines[0]

        anchor = value_cell.find("a", href=True)
        if anchor and anchor["href"].startswith(("http://", "https://")):
            links[key] = anchor["href"]

    if isinstance(parsed.get("bands"), str):
        parsed["bands_list"] = [b.strip() for b in parsed["bands"].split(",") if b.strip()]

    if links:
        parsed["links"] = links

    return parsed


def write_json_atomically(target_path: Path, payload: dict[str, Any]) -> None:
    """Write JSON to a temp file and replace the target atomically."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target_path.parent),
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        tmp_path.replace(target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def build_contest_cache() -> None:
    if OUTPUT_FILE.exists():
        OUTPUT_FILE.unlink()
        print(f"Removed existing {OUTPUT_FILE}.")

    session = requests.Session()
    session.headers.update(HEADERS)

    reference_dt, rss_items = fetch_rss_feed(session, RSS_URL)

    contests: list[dict[str, Any]] = []
    seen_guids: set[str] = set()

    for index, item in enumerate(rss_items, start=1):
        guid = item["guid"]
        if guid and guid in seen_guids:
            continue
        if guid:
            seen_guids.add(guid)

        schedule_fields = parse_schedule_summary(item["schedule_summary"], reference_dt)

        print(f"[{index}/{len(rss_items)}] Scraping: {item['title']}")
        try:
            details = scrape_contest_table(session, item["link"])
            contests.append(
                {
                    **item,
                    **schedule_fields,
                    "details": details,
                }
            )
        except requests.RequestException as exc:
            print(f"  -> Error fetching {item['link']}: {exc}")
            contests.append(
                {
                    **item,
                    **schedule_fields,
                    "details": {},
                    "error": str(exc),
                }
            )

        time.sleep(REQUEST_DELAY_SECONDS)

    cache_payload = {
        "generated_at_utc": format_iso_utc(datetime.now(timezone.utc)),
        "feed_last_build_utc": format_iso_utc(reference_dt),
        "source": RSS_URL,
        "count": len(contests),
        "contests": contests,
    }

    write_json_atomically(OUTPUT_FILE, cache_payload)
    print(f"Done: {len(contests)} contests freshly saved to {OUTPUT_FILE}.")


if __name__ == "__main__":
    build_contest_cache()
