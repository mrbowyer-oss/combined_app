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
@app.route("/weather")
def fetch_weather():
    global cached_weather
    # Weather changes slowly; reuse a recent reading so Open-Meteo is asked at most every 15 minutes
    if is_cache_valid(cached_weather, WEATHER_CACHE_TTL_MINUTES):
        return jsonify(cached_weather['data'])
    try:
        logger.info("Fetching weather data")
        response = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": WEATHER_LATITUDE,
                "longitude": WEATHER_LONGITUDE,
                "current_weather": "true",
                "daily": "sunrise,sunset,precipitation_probability_max",
                "timezone": "Europe/London"
            },
            headers={"User-Agent": "combined-app-weather/1.0"},
            timeout=10
        )
        if not response.ok:
            # Keep Open-Meteo's own reason (e.g. a rate limit) so it shows in the logs and the error
            raise requests.HTTPError(f"Open-Meteo returned {response.status_code}: {response.text[:200]}")

        data = response.json()
        current = data["current_weather"]
        daily = data["daily"]

        wind_speed_mph = round(current["windspeed"] * 0.621371, 1)

        weather_data = {
            "source": "open-meteo.com",
            "temperature": current["temperature"],
            "weather_code": current["weathercode"],
            "wind_speed": wind_speed_mph,
            "precip_chance": daily["precipitation_probability_max"][0],
            "sunrise": daily["sunrise"][0],
            "sunset": daily["sunset"][0]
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
