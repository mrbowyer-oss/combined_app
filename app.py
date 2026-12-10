from flask import Flask, jsonify
from flask_cors import CORS
import requests
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, quote
import datetime
import logging
import re

app = Flask(__name__)
CORS(app)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Configuration
CACHE_TTL_MINUTES = 5  # Cache expires after 5 minutes
GOLF_COURSE_URL = "https://davyhulme.intelligentgolf.co.uk/visitorbooking/"
WEATHER_LATITUDE = 53.455
WEATHER_LONGITUDE = -2.384
WEATHER_CACHE_TTL_MINUTES = 15

# Cache structure: {data: dict, timestamp: datetime}
cached_weather = None
cached_course_status = None
cached_notes = None

# Events
EVENTS_URL = "https://davyhulme.intelligentgolf.co.uk/club_events.php"
EVENTS_CACHE_TTL_MINUTES = 60  # Events change rarely; scrape at most once an hour
cached_events = None


def is_cache_valid(cache_data, ttl_minutes=CACHE_TTL_MINUTES):
    """Check if cached data is still valid based on TTL."""
    if not cache_data or 'timestamp' not in cache_data:
        return False

    elapsed = (datetime.datetime.utcnow() - cache_data['timestamp']).total_seconds()
    return elapsed < (ttl_minutes * 60)


def scrape_golf_course():
    """
    Scrape golf course website for status and notes.
    Returns dict with 'status' and 'notes' keys.
    """
    try:
        logger.info(f"Scraping golf course data from {GOLF_COURSE_URL}")
        response = requests.get(GOLF_COURSE_URL, timeout=10)
        response.raise_for_status()

        soup = BeautifulSoup(response.content, 'html.parser')

        # Extract course status
        course_status_elem = soup.select_one('.coursestatus')
        course_status = course_status_elem.get_text(strip=True) if course_status_elem else None

        # Extract notes
        note_elements = soup.select('.noteContent')
        notes = [note.get_text(strip=True) for note in note_elements]
        combined_notes = "\n\n".join(notes) if notes else None

        logger.info(f"Successfully scraped course data (status: {bool(course_status)}, notes: {len(notes)})")

        return {
            'status': course_status,
            'notes': combined_notes,
            'source': 'davyhulme.intelligentgolf.co.uk'
        }

    except requests.RequestException as e:
        logger.error(f"Network error scraping golf course: {e}")
        raise
    except Exception as e:
        logger.error(f"Unexpected error scraping golf course: {e}")
        raise


@app.route("/")
def home():
    return "Combined scraper app is live."


# ===== WEATHER ROUTES =====
# Weather comes from MET Norway (api.met.no): free, no key, and no shared daily limit.
# Data licence: CC BY 4.0, credit "MET Norway". Their terms ask every app to identify itself.
METNO_HEADERS = {"User-Agent": "combined-app-weather/1.0"}
METNO_FORECAST_URL = "https://api.met.no/weatherapi/locationforecast/2.0/complete"
METNO_SUN_URL = "https://api.met.no/weatherapi/sunrise/3.0/sun"


def _uk_offset_hours(utc_dt):
    """UK clock offset from UTC: +1 during British Summer Time, else 0."""
    def last_sunday(year, month):
        d = datetime.datetime(year, month + 1, 1) - datetime.timedelta(days=1) if month < 12 else datetime.datetime(year, 12, 31)
        return d - datetime.timedelta(days=(d.weekday() + 1) % 7)
    y = utc_dt.year
    bst_start = last_sunday(y, 3).replace(hour=1)
    bst_end = last_sunday(y, 10).replace(hour=1)
    return 1 if bst_start <= utc_dt < bst_end else 0


def _to_uk_local(utc_dt):
    return utc_dt + datetime.timedelta(hours=_uk_offset_hours(utc_dt))


def _metno_symbol_to_wmo(symbol):
    """Map a MET Norway symbol (e.g. 'lightrainshowers_day') to the WMO weather code the homepage icons use."""
    s = (symbol or "").split("_")[0]
    if "thunder" in s:
        return 95
    if "snow" in s or "sleet" in s:
        return 71
    if "showers" in s:
        return 80
    if s.startswith("light") and "rain" in s:
        return 51
    if "rain" in s:
        return 63 if s.startswith("heavy") else 61
    if s == "fog":
        return 45
    if s == "cloudy":
        return 3
    if s in ("fair", "partlycloudy"):
        return 2
    if s == "clearsky":
        return 0
    return 3


@app.route("/weather")
def fetch_weather():
    global cached_weather
    # Weather changes slowly; reuse a recent reading so MET Norway is asked at most every 15 minutes
    if is_cache_valid(cached_weather, WEATHER_CACHE_TTL_MINUTES):
        return jsonify(cached_weather['data'])
    try:
        logger.info("Fetching weather data from MET Norway")
        response = requests.get(
            METNO_FORECAST_URL,
            params={"lat": WEATHER_LATITUDE, "lon": WEATHER_LONGITUDE},
            headers=METNO_HEADERS,
            timeout=10
        )
        if not response.ok:
            raise requests.HTTPError(f"MET Norway returned {response.status_code}: {response.text[:200]}")
        series = response.json()["properties"]["timeseries"]

        now_utc = datetime.datetime.utcnow()
        # The forecast step covering now (series starts at the current hour)
        current = series[0]
        for step in series:
            if datetime.datetime.strptime(step["time"], "%Y-%m-%dT%H:%M:%SZ") <= now_utc:
                current = step
            else:
                break
        details = current["data"]["instant"]["details"]
        symbol = (current["data"].get("next_1_hours") or current["data"].get("next_6_hours") or {}).get("summary", {}).get("symbol_code")

        # MET Norway gives no rain probability for the UK, only hourly amounts.
        # "Chance of rain" is the share of the next 12 hours with rain forecast (0.1 mm or more).
        today_uk = _to_uk_local(now_utc).date()
        window_start = now_utc.replace(minute=0, second=0, microsecond=0)
        window_end = window_start + datetime.timedelta(hours=12)
        hours = wet = 0
        rain_mm = 0.0
        for step in series:
            t = datetime.datetime.strptime(step["time"], "%Y-%m-%dT%H:%M:%SZ")
            nxt = step["data"].get("next_1_hours")
            if not nxt or t < window_start:
                continue
            if t >= window_end:
                break
            amount = nxt.get("details", {}).get("precipitation_amount", 0.0)
            hours += 1
            rain_mm += amount
            if amount >= 0.1:
                wet += 1
        precip_chance = round(100 * wet / hours) if hours else 0

        # Sunrise and sunset, as UK local times like Open-Meteo gave them ("2026-12-10T08:14")
        sunrise = sunset = None
        try:
            offset = _uk_offset_hours(now_utc)
            sun = requests.get(
                METNO_SUN_URL,
                params={"lat": WEATHER_LATITUDE, "lon": WEATHER_LONGITUDE,
                        "date": today_uk.isoformat(), "offset": f"+{offset:02d}:00"},
                headers=METNO_HEADERS,
                timeout=10
            )
            sun.raise_for_status()
            props = sun.json()["properties"]
            sunrise = props.get("sunrise", {}).get("time", "")[:16] or None
            sunset = props.get("sunset", {}).get("time", "")[:16] or None
        except Exception as e:
            logger.warning(f"Could not fetch sunrise/sunset: {e}")

        weather_data = {
            "source": "MET Norway (api.met.no), CC BY 4.0",
            "temperature": details["air_temperature"],
            "weather_code": _metno_symbol_to_wmo(symbol),
            "symbol": symbol,
            "wind_speed": round(details["wind_speed"] * 2.236936, 1),  # m/s to mph
            "precip_chance": precip_chance,
            "precip_mm_next_12h": round(rain_mm, 1),
            "sunrise": sunrise,
            "sunset": sunset
        }

        cached_weather = {
            'data': weather_data,
            'timestamp': datetime.datetime.utcnow()
        }

        logger.info("Successfully fetched weather data")
        return jsonify(weather_data)

    except requests.RequestException as e:
        logger.error(f"Weather API request failed: {e}")
        # Serve the last good reading rather than nothing
        if cached_weather:
            return jsonify(cached_weather['data'])
        return jsonify({"error": "Weather service unavailable", "detail": str(e)[:300]}), 503
    except Exception as e:
        logger.error(f"Unexpected error fetching weather: {e}")
        if cached_weather:
            return jsonify(cached_weather['data'])
        return jsonify({"error": "Internal server error"}), 500


@app.route("/cached-weather")
def get_cached_weather():
    if is_cache_valid(cached_weather):
        age_seconds = (datetime.datetime.utcnow() - cached_weather['timestamp']).total_seconds()
        logger.info(f"Returning cached weather data (age: {age_seconds:.0f}s)")
        return jsonify(cached_weather['data'])

    logger.warning("No valid cached weather available")
    return jsonify({"error": "No cached weather available or cache expired"}), 404


# ===== COURSE STATUS ROUTES =====
@app.route("/course-status")
def scrape_course_status():
    global cached_course_status
    try:
        scraped_data = scrape_golf_course()

        status_data = {
            "status": scraped_data['status'],
            "source": scraped_data['source']
        }

        cached_course_status = {
            'data': status_data,
            'timestamp': datetime.datetime.utcnow()
        }

        return jsonify(status_data)

    except requests.RequestException as e:
        logger.error(f"Failed to scrape course status: {e}")
        return jsonify({"error": "Course website unavailable"}), 503
    except Exception as e:
        logger.error(f"Unexpected error scraping course status: {e}")
        return jsonify({"error": "Internal server error"}), 500


@app.route("/cached-course")
def get_cached_course_status():
    if is_cache_valid(cached_course_status):
        age_seconds = (datetime.datetime.utcnow() - cached_course_status['timestamp']).total_seconds()
        logger.info(f"Returning cached course status (age: {age_seconds:.0f}s)")
        return jsonify(cached_course_status['data'])

    logger.warning("No valid cached course status available")
    return jsonify({"error": "No cached course status available or cache expired"}), 404


# ===== NOTES ROUTES =====
@app.route("/notes")
def scrape_notes():
    global cached_notes
    try:
        scraped_data = scrape_golf_course()

        notes_data = {
            "note": scraped_data['notes'],
            "source": scraped_data['source']
        }

        cached_notes = {
            'data': notes_data,
            'timestamp': datetime.datetime.utcnow()
        }

        return jsonify(notes_data)

    except requests.RequestException as e:
        logger.error(f"Failed to scrape notes: {e}")
        return jsonify({"error": "Course website unavailable"}), 503
    except Exception as e:
        logger.error(f"Unexpected error scraping notes: {e}")
        return jsonify({"error": "Internal server error"}), 500


@app.route("/cached-notes")
def get_cached_notes():
    if is_cache_valid(cached_notes):
        age_seconds = (datetime.datetime.utcnow() - cached_notes['timestamp']).total_seconds()
        logger.info(f"Returning cached notes (age: {age_seconds:.0f}s)")
        return jsonify(cached_notes['data'])

    logger.warning("No valid cached notes available")
    return jsonify({"error": "No cached notes available or cache expired"}), 404


# ===== EVENTS ROUTE =====
def _absolute_url(path):
    """Make an IntelligentGolf relative path absolute, encoding spaces and other unsafe characters."""
    return urljoin(EVENTS_URL, quote(path, safe="/:?=&%()'"))


def _scrape_event_detail(ticket_url):
    """Read one event's ticket page for its full date, description and sold-out state."""
    detail = {"date": None, "description": None, "sold_out": None}
    try:
        response = requests.get(ticket_url, timeout=8)
        response.raise_for_status()
        soup = BeautifulSoup(response.content, 'html.parser')
        text = soup.get_text("\n", strip=True)

        # e.g. "Saturday 19/12/2026"
        m = re.search(r'\b(\d{2})/(\d{2})/(\d{4})\b', text)
        if m:
            detail["date"] = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"

        # The description sits between the date line and the ticket counter
        if m:
            after = text[m.end():]
            cut = re.split(r'\n(?:SOLD OUT|\d+\n\s*tickets available|Prices:)', after, maxsplit=1)[0]
            description = re.sub(r'\s+', ' ', cut)
            # IntelligentGolf stores some emoji as a lone "?"; drop those
            description = re.sub(r'(?:^|\s)\?(?=\s|$)', '', description).strip()
            detail["description"] = description or None

        detail["sold_out"] = bool(re.search(r'SOLD OUT', text)) or bool(re.search(r'\n0\n\s*tickets available', text))
    except requests.RequestException as e:
        logger.warning(f"Could not read event page {ticket_url}: {e}")
    return detail


def scrape_events():
    """Scrape the public IntelligentGolf club events list."""
    logger.info(f"Scraping events from {EVENTS_URL}")
    response = requests.get(EVENTS_URL, timeout=10)
    response.raise_for_status()
    soup = BeautifulSoup(response.content, 'html.parser')

    events = []
    for el in soup.select('.events-list .event'):
        name_el = el.select_one('.event-name')
        if not name_el:
            continue
        image_el = el.select_one('.event-image')
        image = None
        if image_el and image_el.get('style'):
            # Match the quote that opens url(...) so filenames like "party (1).png" stay whole
            m = re.search(r"url\((['\"]?)(.*?)\1\)", image_el['style'])
            if m:
                image = _absolute_url(m.group(2))
        event_url = el.get('data-event-url', '')
        link = urljoin(EVENTS_URL, event_url.split('&return=')[0]) if event_url else EVENTS_URL
        prices = [p.get_text(" ", strip=True) for p in el.select('.event-price .badge')]
        price_text = el.select_one('.event-price').get_text(" ", strip=True) if el.select_one('.event-price') else ""

        events.append({
            "id": el.get('data-event-id'),
            "name": name_el.get_text(strip=True),
            "date_text": el.select_one('.event-date').get_text(strip=True) if el.select_one('.event-date') else None,
            "image": image,
            "link": link,
            "prices": prices,
            "sold_out": "SOLD OUT" in price_text.upper(),
        })

    # Fill in full dates and descriptions from each ticket page, in parallel
    with ThreadPoolExecutor(max_workers=5) as pool:
        details = list(pool.map(lambda e: _scrape_event_detail(e["link"]), events))
    for event, detail in zip(events, details):
        event["date"] = detail["date"]
        event["description"] = detail["description"]
        event["sold_out"] = event["sold_out"] or bool(detail["sold_out"])

    logger.info(f"Successfully scraped {len(events)} events")
    return events


@app.route("/events")
def get_events():
    """Upcoming club events from IntelligentGolf, cached for an hour."""
    global cached_events
    if is_cache_valid(cached_events, EVENTS_CACHE_TTL_MINUTES):
        return jsonify(cached_events['data'])

    try:
        events_data = {
            "events": scrape_events(),
            "source": "davyhulme.intelligentgolf.co.uk",
            "updated": datetime.datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
        }
        cached_events = {'data': events_data, 'timestamp': datetime.datetime.utcnow()}
        return jsonify(events_data)

    except Exception as e:
        logger.error(f"Failed to scrape events: {e}")
        # Serve the last good list rather than nothing
        if cached_events:
            return jsonify(cached_events['data'])
        return jsonify({"error": "Events unavailable"}), 503


# ===== COMBINED ROUTE (BONUS) =====
@app.route("/course-info")
def get_combined_course_info():
    """
    Get both course status and notes in a single request.
    More efficient than calling both endpoints separately.
    """
    global cached_course_status, cached_notes

    try:
        scraped_data = scrape_golf_course()

        combined_data = {
            "status": scraped_data['status'],
            "notes": scraped_data['notes'],
            "source": scraped_data['source']
        }

        # Update both caches
        timestamp = datetime.datetime.utcnow()

        cached_course_status = {
            'data': {"status": scraped_data['status'], "source": scraped_data['source']},
            'timestamp': timestamp
        }

        cached_notes = {
            'data': {"note": scraped_data['notes'], "source": scraped_data['source']},
            'timestamp': timestamp
        }

        logger.info("Successfully fetched combined course info")
        return jsonify(combined_data)

    except requests.RequestException as e:
        logger.error(f"Failed to scrape combined course info: {e}")
        return jsonify({"error": "Course website unavailable"}), 503
    except Exception as e:
        logger.error(f"Unexpected error scraping combined course info: {e}")
        return jsonify({"error": "Internal server error"}), 500


if __name__ == "__main__":
    app.run(debug=True)
