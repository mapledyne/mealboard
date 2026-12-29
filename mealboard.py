"""Download all of the mealboard recipes."""
import base64
import collections
import csv
import io
import itertools
import math
import requests
import statistics
import sys
import re
import json
import hashlib
import os
import time
import argparse
from datetime import date, datetime, timedelta
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from tqdm import tqdm

load_dotenv()

OUTPUT_DIR = "./recipes"
STATE_FILE = os.path.join(OUTPUT_DIR, ".mealboard-state.json")
IMAGE_DIR = os.path.join(OUTPUT_DIR, "images")
IMAGE_STATE_FILE = os.path.join(OUTPUT_DIR, ".mealboard-images.json")
IMAGE_TIMEOUT = 15  # Seconds to wait for an image site to respond
IMAGE_MAX_BYTES = 50 * 1024 * 1024
IMAGE_RETRY_DAYS = 7  # How long to wait before trying a broken image link again
REQUEST_TIMEOUT = 30  # Seconds to wait for the server to respond
REQUEST_DELAY = 0.1  # Seconds to pause between recipes
MAX_RETRIES = 5
MEAL_PLAN_DIR = "./mealplan"
MEAL_PLAN_FILE = os.path.join(MEAL_PLAN_DIR, "mealplan.csv")
RECIPES_FILE = os.path.join(MEAL_PLAN_DIR, "recipes.csv")
MEAL_PLAN_COLUMNS = ["date", "meal", "name", "servings", "notes", "leftover", "source_type"]
RECIPE_COLUMNS = ["name", "categories", "rating", "prep_minutes", "cook_minutes", "servings",
                  "ingredients", "created_date", "source"]
BRIEF_FILE = os.path.join(MEAL_PLAN_DIR, "brief.md")
BRIEF_MAX_CHARS = 17500  # Leaves some room below 18,000 characters, or about 5,000 tokens
CHARS_PER_TOKEN = 3.6
STAPLES = "Every Week"  # A grocery list on the calendar, not a meal
NIGHT_TYPES = {"Dine Out": "Dine out", "Order Takeout": "Takeout", "Dinner Redux (Leftovers)": "Leftovers"}
WEEKDAYS = ["Tue", "Wed", "Thu", "Fri", "Sat", "Sun", "Mon"]  # Weeks start on shopping day
FORGOTTEN_DAYS = 548  # A favorite not planned for 18 months counts as forgotten
NOT_DINNER = {"Breakfast", "Dessert", "Cookie or Bar", "Cake", "Pie etc.", "Frozen Desserts", "Drinks", "Snacks"}
MEAL_ORDER = ["breakfast", "lunch", "dinner", "snacks"]
# Signs of text that was decoded with the wrong character set. The escapes are
# "\u00ac\u2020", "\u00e2\u20ac", "\u00c3\u00a9" and the Unicode replacement character.
GARBLED_TEXT = re.compile("\\u00ac\\u2020|\\u00e2\\u20ac|\\u00c3\\u00a9|\\ufffd")
# Common HTML tags, and character codes such as "&nbsp;"
HTML_CODE = re.compile(
    r"</?(?:a|b|blockquote|br|div|em|font|h[1-6]|hr|i|img|li|ol|p|span|strong|sub|sup|table|tbody|td|th|tr|u|ul)"
    r"(?:\s[^<>]*)?/?>|&(?:[a-z]{2,8}|#\d+|#x[0-9a-f]+);", re.IGNORECASE)
PREPARATION_LIMIT = 8000  # Mealboard seems to cut directions off at this length
SNIPPET_CONTEXT = 25  # Characters to show on each side of garbled text
# A fixed bar width, with the changing recipe name last, keeps the bar from moving
BAR_FORMAT = "{desc}: {percentage:3.0f}%|{bar:30}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}]{postfix}"

def get_config():
    """Retrieve configuration from environment variables or command-line arguments."""
    # Define command-line arguments
    parser = argparse.ArgumentParser(description="Retrieve configuration for the script.")
    parser.add_argument("--username", type=str, help="Mealboard Username.")
    parser.add_argument("--password", type=str, help="Mealboard Password.")
    parser.add_argument("--base_url", type=str, help="Base URL for the API.")
    parser.add_argument("--full", action="store_true", help="Download every recipe, not just new or changed ones.")
    parser.add_argument("--no-images", action="store_true", help="Don't download recipe photos.")
    parser.add_argument("--plan-brief", action="store_true",
                        help="Only rewrite the meal planning brief from the saved CSV files, without logging in.")

    # Parse the command-line arguments
    args = parser.parse_args()

    # Command-line arguments take precedence over environment variables
    config = {
        "username": args.username or os.getenv("MEALBOARD_USERNAME", ""),
        "password": args.password or os.getenv("MEALBOARD_PASSWORD", ""),
        "base_url": args.base_url or os.getenv("MEALBOARD_BASE_URL", "https://server.mealboardapp.com/"),
        "full": args.full,
        "images": not args.no_images,
        "plan_brief": args.plan_brief,
    }

    if config["plan_brief"]:
        return config  # Only reads local files, so no login is needed

    if not config["username"]:
        sys.exit("Error: Username must be set via .env file or command line (--username).")
    if not config["password"]:
        sys.exit("Error: Password must be set via .env file or command line (--password).")

    return config

def print_response(response: requests.Response) -> None:
    print(f"Status Code: {response.status_code}\n")
    print(f"Headers: {response.headers}\n")
    print(f"Cookies: {requests.utils.dict_from_cookiejar(response.cookies)}\n")
    print("Body:")
    print(response.text)


def check_response(response, message="Something went wrong"):

    if response.status_code != 200:
        print(f"{message}:")
        print_response(response) 
        sys.exit(1)

def create_session():
    """Create a session that backs off and retries when the server is busy or unreachable."""
    retry = Retry(
        total=MAX_RETRIES,
        backoff_factor=1,
        status_forcelist=[429, 502, 503, 504],
        # POST isn't retried by default, but ours only log in and read recipes
        allowed_methods=["GET", "POST"],
        # Return the last response so that check_response can report it
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    return session

def login(base_url, user, password, req):
    """Log in and return the Authorization header value for later requests."""
    response = req.post(f"{base_url}mealboard/login", json={'email': user, 'password': password},
                        timeout=REQUEST_TIMEOUT)
    check_response(response, "Unable to log in")

    # The server returns the token with its "Bearer " prefix already included
    token = response.json().get('token')
    if not token:
        sys.exit("Error: Mealboard's login response did not include a token.")
    return token

def recipe_path(name):
    """Return the output path for a recipe, replacing invalid filename characters with "_"."""
    safe_name = re.sub(r'[<>:"/\\|?*]', '_', name)
    return os.path.join(OUTPUT_DIR, f"{safe_name}.json")


def fingerprint(recipe):
    """Hash a recipe's list entry, so that we can tell when it changes."""
    return hashlib.sha256(json.dumps(recipe, sort_keys=True).encode("utf-8")).hexdigest()


def load_state(path):
    """Load what earlier runs recorded, or nothing if there's no usable record."""
    try:
        with open(path, encoding="utf-8") as state_file:
            return json.load(state_file)
    except (FileNotFoundError, ValueError):
        return {}


def replace_file(path, data):
    """Write bytes to a file, using a temporary file so an interruption can't corrupt it."""
    temp_path = path + ".tmp"
    with open(temp_path, "wb") as temp_file:
        temp_file.write(data)
    os.replace(temp_path, path)


def write_json(path, data):
    replace_file(path, json.dumps(data, indent=4).encode("utf-8"))


def load_recipe(name):
    """Load a saved recipe, raising OSError or ValueError if it can't be read."""
    with open(recipe_path(name), encoding="utf-8") as recipe_file:
        recipe = json.load(recipe_file)
    if not isinstance(recipe, dict):
        raise ValueError("not a recipe")
    return recipe


def needs_download(recipe, state):
    """Mealboard has no modified date, so compare list entries with the last run instead."""
    name = recipe['name']
    return state.get(name) != fingerprint(recipe) or not os.path.exists(recipe_path(name))


def save_recipes(recipes, state, base_url, user, token, req):
    url = f"{base_url}mealboard/getrecipe/{user}"
    headers = {'Authorization': token}

    try:
        with tqdm(total=len(recipes), desc="Downloading", bar_format=BAR_FORMAT) as pbar:
            for recipe in recipes:
                name = recipe['name']
                pbar.set_postfix_str(name[:40])
                try:
                    response = req.post(url, json={'recipeName': name}, headers=headers,
                                        timeout=REQUEST_TIMEOUT)
                    check_response(response, f"Error loading recipe: {name}")
                    json_data = response.json()

                    write_json(recipe_path(name), json_data)
                except Exception as e:
                    tqdm.write(f"Error processing recipe '{name}': {e}")
                    raise

                state[name] = fingerprint(recipe)
                pbar.update(1)
                time.sleep(REQUEST_DELAY)
    finally:
        # Keep the progress made so far, even if the run is interrupted
        write_json(STATE_FILE, state)


class ImageError(Exception):
    """An image couldn't be fetched. Lasting errors aren't worth retrying on the next run."""
    def __init__(self, message, lasting):
        super().__init__(message)
        self.lasting = lasting


def create_image_session():
    """Create a session for image sites. It never carries the Mealboard token."""
    # Give up quickly, since one slow site shouldn't hold up the whole export
    retry = Retry(total=2, connect=0, read=0, backoff_factor=1,
                  status_forcelist=[429, 502, 503, 504],
                  respect_retry_after_header=False, raise_on_status=False)
    session = requests.Session()
    session.headers["User-Agent"] = "Mozilla/5.0 (compatible; mealboard-exporter)"
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    return session


def image_extension(data):
    """Identify an image from its contents, since URLs and headers can be wrong."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return ".avif"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1"):
        return ".heic"
    if data.startswith(b"BM"):
        return ".bmp"
    return None


def fetch_image(source, session):
    """Return the bytes of an image, given a web link or base64 data."""
    if not source.lower().startswith(("http://", "https://")):
        try:
            return base64.b64decode(source.split(",", 1)[-1])
        except ValueError:
            raise ImageError("not a web link or image data", lasting=True)

    try:
        with session.get(source, timeout=IMAGE_TIMEOUT, stream=True) as response:
            status = response.status_code
            if status != 200:
                raise ImageError(f"HTTP {status}", lasting=status < 500 and status != 429)
            data = bytearray()
            for chunk in response.iter_content(65536):
                data += chunk
                if len(data) > IMAGE_MAX_BYTES:
                    raise ImageError("file is too large", lasting=True)
            return bytes(data)
    except (requests.RequestException, UnicodeError) as e:
        raise ImageError(type(e).__name__, lasting=False)


def save_image(name, source, session):
    """Download a recipe's image and return its path relative to the recipe's JSON file."""
    data = fetch_image(source, session)
    extension = image_extension(data)
    if not extension:
        raise ImageError("not an image", lasting=True)

    stem = os.path.splitext(os.path.basename(recipe_path(name)))[0]
    replace_file(os.path.join(IMAGE_DIR, stem + extension), data)
    return f"images/{stem}{extension}"


def set_local_path(name, local_path):
    """Record an image's location in the recipe's JSON file."""
    path = recipe_path(name)
    with open(path, encoding="utf-8") as recipe_file:
        recipe = json.load(recipe_file)
    if recipe["photo"].get("localPath") != local_path:
        recipe["photo"]["localPath"] = local_path
        write_json(path, recipe)


def find_missing_images(names, state, retry_failed):
    """Return (name, source, source hash) for each image to download."""
    missing = []
    for name in names:
        try:
            source = (load_recipe(name).get("photo") or {}).get("url")
        except (OSError, ValueError):
            continue  # Reported by check_recipes
        if not source:
            continue

        source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        entry = state.get(name, {})
        if entry.get("source") == source_hash:
            if "failed" in entry:
                if not retry_failed and time.time() - entry["failed"] < IMAGE_RETRY_DAYS * 86400:
                    continue
            elif os.path.exists(os.path.join(OUTPUT_DIR, entry["path"])):
                # Downloading a recipe again drops its localPath, so put it back
                set_local_path(name, entry["path"])
                continue
        missing.append((name, source, source_hash))
    return missing


def save_images(names, retry_failed):
    """Download new or changed recipe images, and link them from the JSON files."""
    os.makedirs(IMAGE_DIR, exist_ok=True)
    state = load_state(IMAGE_STATE_FILE)
    missing = find_missing_images(names, state, retry_failed)
    print(f"{len(missing)} photos to download.")
    if not missing:
        return

    session = create_image_session()
    failures = []
    online = False

    def record_failure(name, source_hash):
        # Keep the old path so that a later success can clean up the old image
        entry = {"source": source_hash, "failed": time.time()}
        if "path" in state.get(name, {}):
            entry["path"] = state[name]["path"]
        state[name] = entry

    try:
        with tqdm(total=len(missing), desc="Photos", bar_format=BAR_FORMAT) as pbar:
            for name, source, source_hash in missing:
                pbar.set_postfix_str(name[:40])
                try:
                    local_path = save_image(name, source, session)
                except ImageError as e:
                    failures.append((name, source_hash, e))
                    if e.lasting:
                        record_failure(name, source_hash)
                else:
                    online = True
                    set_local_path(name, local_path)
                    old_path = state.get(name, {}).get("path")
                    state[name] = {"source": source_hash, "path": local_path}
                    if old_path and old_path.lower() != local_path.lower():
                        old_file = os.path.join(OUTPUT_DIR, old_path)
                        if os.path.exists(old_file):
                            os.remove(old_file)
                pbar.update(1)
                time.sleep(REQUEST_DELAY)

        # If other images worked, a site we couldn't reach is probably gone. If none
        # did, the problem may be our own connection, so try them all again next time.
        if online:
            for name, source_hash, error in failures:
                if str(error) in ("ConnectionError", "ConnectTimeout", "ReadTimeout", "SSLError"):
                    record_failure(name, source_hash)
    finally:
        write_json(IMAGE_STATE_FILE, state)

    if failures:
        print(f"{len(failures)} photos couldn't be downloaded:")
        for name, _, error in failures:
            print(f"  {name}: {error}")


def text_fields(value, field=""):
    """Yield (field, text) for every string in a recipe, including nested ones."""
    if isinstance(value, str):
        yield field, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from text_fields(item, f"{field}.{key}" if field else key)
    elif isinstance(value, list):
        for number, item in enumerate(value, start=1):
            yield from text_fields(item, f"{field}[{number}]")


def snippet(text, match):
    """Return the text around a match, on a single line."""
    start = max(match.start() - SNIPPET_CONTEXT, 0)
    end = match.end() + SNIPPET_CONTEXT
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return prefix + " ".join(text[start:end].split()) + suffix


def check_recipes(names):
    """Check saved recipes for problems, returning {reason: [(name, detail), ...]}."""
    problems = {
        "Garbled characters": [],
        "Possibly cut off": [],
        "No directions": [],
        "No ingredients": [],
        "Unreadable": [],
        "Possible leftover HTML": [],
    }

    for name in sorted(set(names), key=lambda name: (name.casefold(), name)):
        try:
            recipe = load_recipe(name)
        except FileNotFoundError:
            problems["Unreadable"].append((name, "file is missing"))
            continue
        except (OSError, ValueError):
            problems["Unreadable"].append((name, "file isn't a valid JSON recipe"))
            continue

        fields = list(text_fields(recipe))
        for field, text in fields:
            match = GARBLED_TEXT.search(text)
            if match:
                problems["Garbled characters"].append((name, f"{field}: {snippet(text, match)}"))
                break

        preparation = recipe.get("preparation") or ""
        if len(preparation) >= PREPARATION_LIMIT:
            problems["Possibly cut off"].append((name, ""))
        if not preparation.strip():
            problems["No directions"].append((name, ""))
        if not recipe.get("ingredients"):
            problems["No ingredients"].append((name, ""))
        if any(HTML_CODE.search(text) for _, text in fields):
            problems["Possible leftover HTML"].append((name, ""))

    return problems


def print_problems(problems):
    """Print the recipes found by check_recipes, grouped by reason."""
    to_check = {name for found in problems.values() for name, _ in found}
    if not to_check:
        print("\nNo recipes to check.")
        return

    print("\nRecipes to check")
    for reason, found in problems.items():
        if found:
            print(f"\n{reason} ({len(found)}):")
            for name, detail in found:
                print(f"  {name}")
                if detail:
                    print(f"    {detail}")
    print(f"\nTotal: {len(to_check)} unique recipes to check.")


def write_csv(path, columns, rows):
    """Write rows to a CSV file that Excel can open, returning whether it worked."""
    text = io.StringIO(newline="")
    writer = csv.DictWriter(text, fieldnames=columns)
    writer.writeheader()
    writer.writerows(rows)

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        replace_file(path, text.getvalue().encode("utf-8-sig", errors="replace"))
    except OSError as e:
        print(f"Warning: couldn't write {path} ({type(e).__name__}). Is it open in another program?")
        if os.path.exists(path + ".tmp"):
            os.remove(path + ".tmp")
        return False
    return True


def meal_plan_sort_key(row):
    """Sort by date, then by meal in the order they're eaten, then by name."""
    meal = row["meal"].casefold()
    if meal in MEAL_ORDER:
        rank = MEAL_ORDER.index(meal)
    else:
        rank = len(MEAL_ORDER) if meal else len(MEAL_ORDER) + 1
    return row["date"], rank, meal, row["name"].casefold(), row["name"]


def meal_plan_rows(days):
    """Convert Mealboard's calendar to sorted CSV rows, raising ValueError if it looks wrong."""
    rows = []
    try:
        for day in days:
            date = datetime.strptime(day["dateStr"][:10], "%Y-%m-%d").strftime("%Y-%m-%d")
            for item in day["mealPlanItems"]:
                rows.append({
                    "date": date,
                    "meal": (item["mealTypeName"] or "").strip(),
                    "name": item["name"].strip(),
                    "servings": item.get("servingsToPrepare"),
                    "notes": item.get("notes"),
                    "leftover": item.get("isLeftover"),
                    "source_type": item.get("sourceType"),
                })
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise ValueError("the response wasn't in the expected format") from e
    if not rows:
        raise ValueError("the response was empty")
    return sorted(rows, key=meal_plan_sort_key)


def save_meal_plan(base_url, user, token, req):
    """Download the meal calendar to a CSV, returning its rows, or None if that failed."""
    try:
        response = req.get(f"{base_url}mealboard/mealplans/{user}", headers={'Authorization': token},
                           timeout=REQUEST_TIMEOUT)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        try:
            days = response.json()
        except ValueError:
            raise ValueError("the response wasn't JSON")
        rows = meal_plan_rows(days)
    except (requests.RequestException, ValueError) as e:
        # Request errors can include the account's address, so only show their type
        reason = type(e).__name__ if isinstance(e, requests.RequestException) else e
        print(f"Warning: couldn't download the meal plan: {reason}. Any existing CSV was kept.")
        return None

    if not write_csv(MEAL_PLAN_FILE, MEAL_PLAN_COLUMNS, rows):
        return None
    print(f"Meal plan: {len(rows)} rows, from {rows[0]['date']} to {rows[-1]['date']}.")
    return rows


def known_number(value):
    """Return a number as it was given, or a blank if it's missing or zero."""
    try:
        return value if float(value) else ""
    except (TypeError, ValueError):
        return ""


def iso_date(value):
    """Convert a saved recipe's month-first date to YYYY-MM-DD."""
    try:
        return datetime.strptime(value[:10], "%m-%d-%Y").strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return ""


def recipe_rows(names):
    """Summarize saved recipes as CSV rows. Unreadable ones are left to check_recipes."""
    rows = []
    for name in sorted(set(names), key=lambda name: (name.casefold(), name)):
        try:
            recipe = load_recipe(name)
        except (OSError, ValueError):
            continue

        ingredients = [i["name"].strip() for i in recipe.get("ingredients") or []
                       if i.get("name") and not i.get("isGroupHeader")]
        rows.append({
            "name": name.strip(),
            "categories": "; ".join(c.strip() for c in recipe.get("categories") or [] if c),
            "rating": known_number(recipe.get("rating")),
            "prep_minutes": known_number(recipe.get("prepTime")),
            "cook_minutes": known_number(recipe.get("cookingTime")),
            "servings": known_number(recipe.get("numServings")),
            "ingredients": "; ".join(ingredients),
            "created_date": iso_date(recipe.get("createdDate")),
            "source": recipe.get("source"),
        })
    return rows


def print_unmatched(meal_plan, recipes):
    """Print the planned recipes that aren't in the recipe list, most frequent first."""
    names = {row["name"] for row in recipes}
    unmatched = collections.Counter(row["name"] for row in meal_plan
                                    if row["source_type"] == "Recipe" and row["name"] not in names)
    print(f"{sum(unmatched.values())} meal plan recipe rows have no match in recipes.csv.")
    for name, count in sorted(unmatched.items(), key=lambda item: (-item[1], item[0].casefold()))[:20]:
        print(f"  {count} x {name}")


def read_csv(path):
    try:
        with open(path, encoding="utf-8-sig", newline="") as csv_file:
            return list(csv.DictReader(csv_file))
    except FileNotFoundError:
        sys.exit(f"Error: {path} not found. Run without --plan-brief first to download it.")


def years_ago(day, today, before, after):
    """Return how many years ago a date was near today's time of year, or 0 if it wasn't.

    It can be up to "before" days earlier or "after" days later than the anniversary.
    """
    age = (today - day).days
    years = round((age - (before - after) / 2) / 365.25)
    offset = age - years * 365.25
    return years if years >= 1 and -after <= offset <= before else 0


def split_categories(recipe):
    return [c for c in recipe["categories"].split("; ") if c] if recipe else []


def total_minutes(recipe):
    """Return a recipe's known minutes, and whether both prep and cook times are known."""
    times = [int(float(recipe[key])) for key in ("prep_minutes", "cook_minutes") if recipe and recipe[key]]
    return sum(times), len(times) == 2


def describe(recipe):
    """Return a recipe's minutes, rating and categories as table cells."""
    minutes, complete = total_minutes(recipe)
    time_text = f"{minutes}{'' if complete else '+'}" if minutes else "?"
    return f"{time_text} | {recipe['rating'] or '?'} | {', '.join(split_categories(recipe))}"


def table(columns, rows):
    return "\n".join([" | ".join(columns), "|".join(["---"] * len(columns)), *rows]) if rows else "None."


def cell(name):
    return name.replace("|", "/")


def plan_by_week(items):
    """List planned items by day, under a heading for each Tuesday to Monday week."""
    lines = []
    week = None
    for day, day_items in itertools.groupby(items, key=lambda item: item["day"]):
        tuesday = day - timedelta(days=(day.weekday() - 1) % 7)
        if tuesday != week:
            week = tuesday
            lines.append(f"Week of Tue {week}")
        meals = {}
        for item in day_items:
            names = meals.setdefault(item["meal"] or "Unknown", [])
            if item["name"] not in names:
                names.append(item["name"])
        lines.append(f"- {day:%a %m-%d}: " + ". ".join(f"{meal}: {'; '.join(names)}" for meal, names in meals.items()))
    return "\n".join(lines) or "None."


def weekday_pattern(history, recipes, start, end):
    """Return {weekday: (number of days, night type counts, median minutes)} for a period."""
    nights = {weekday: collections.Counter() for weekday in WEEKDAYS}
    times = {weekday: [] for weekday in WEEKDAYS}
    # Many dinners have no meal type, so include unknown meals here
    evening = [i for i in history if start <= i["day"] <= end and i["meal"] in ("Dinner", "")]
    for day, day_items in itertools.groupby(evening, key=lambda item: item["day"]):
        names = {}
        for item in day_items:
            names[item["name"]] = names.get(item["name"]) or item["meal"]
        weekday = f"{day:%a}"
        nights[weekday].update(NIGHT_TYPES[name] for name in names if name in NIGHT_TYPES)
        # Dishes are cooked side by side, so use the longest one as the day's cook time
        longest = max((total_minutes(recipes.get(name))[0] for name, meal in names.items()
                       if name not in NIGHT_TYPES
                       and (meal or not NOT_DINNER.intersection(split_categories(recipes.get(name))))), default=0)
        if longest:
            times[weekday].append(longest)

    days = collections.Counter(f"{start + timedelta(days=n):%a}" for n in range((end - start).days + 1))
    return {w: (days[w], nights[w], round(statistics.median(times[w])) if times[w] else None) for w in WEEKDAYS}


def weekday_section(history, recipes, today):
    first_day = history[0]["day"] if history else today
    year = weekday_pattern(history, recipes, max(today - timedelta(days=363), first_day), today)
    recent = weekday_pattern(history, recipes, max(today - timedelta(days=55), first_day), today)
    rows = []
    for weekday in WEEKDAYS:
        cells = [weekday]
        for days, nights, minutes in (year[weekday], recent[weekday]):
            cells += [f"{nights[night]}/{days}" for night in NIGHT_TYPES.values()]
            cells.append(str(minutes or "?"))
        rows.append(" | ".join(cells))
    columns = ["Day"] + [f"{name} {period}" for period in ("12mo", "8wk")
                         for name in (*NIGHT_TYPES.values(), "Cook min")]
    return table(columns, rows)


def category_section(meals, recipes, today):
    """Compare each category's share of planned recipes with the same weeks in past years."""
    recent, past = collections.Counter(), collections.Counter()
    recent_total = past_total = 0
    for item in meals:
        categories = split_categories(recipes.get(item["name"]))
        if not categories:
            continue
        if (today - item["day"]).days < 56:
            recent.update(categories)
            recent_total += 1
        elif years_ago(item["day"], today, before=55, after=0):
            past.update(categories)
            past_total += 1

    def share(counts, total, category):
        return round(100 * counts[category] / total) if total else 0

    shares = [(c, share(recent, recent_total, c), share(past, past_total, c)) for c in recent | past]
    shares.sort(key=lambda row: (-max(row[1:]), row[0]))
    rows = [f"{c} | {now}% | {then}% | {f'{now - then:+d}' if now != then else 0}" for c, now, then in shares if max(now, then) >= 4]
    return (f"Share of planned recipes: {recent_total} recent, {past_total} past. Recipes can have several categories.\n\n"
            + table(["Category", "Last 8wk", "Past years", "Change"], rows))


def build_brief(plan, recipe_list, today, scale=1.0):
    """Build the meal planning brief. A scale below 1 shortens the suggestion lists."""
    recipes = {row["name"]: row for row in recipe_list}
    items = [{**row, "day": date.fromisoformat(row["date"])} for row in plan if row["name"] != STAPLES]
    history = [item for item in items if item["day"] <= today]
    future = [item for item in items if item["day"] > today]
    meals = [item for item in history if item["name"] not in NIGHT_TYPES]

    dates = {}
    for item in meals:
        dates.setdefault(item["name"], set()).add(item["day"])
    dates = {name: sorted(days) for name, days in dates.items()}
    seasonal_years = {name: {y for d in days if (y := years_ago(d, today, before=45, after=45))}
                      for name, days in dates.items()}
    upcoming = {item["name"] for item in future}
    last_day = today + timedelta(days=21)

    def limit(count):
        return max(int(count * scale), 1)

    favorites = []
    forgotten = []
    for name, days in dates.items():
        if len(days) < 4 or name not in recipes or name in upcoming:
            continue
        seasons = {day.month % 12 // 3 for day in days}
        if seasonal_years[name] or len(seasons) >= 3:
            age = (today - days[-1]).days
            if age > FORGOTTEN_DAYS:
                forgotten.append(name)
                continue
            gap = statistics.median((b - a).days for a, b in zip(days, days[1:]))
            favorites.append((age / gap, name))
    favorites = [(score, name) for score, name in sorted(favorites, key=lambda f: (-f[0], f[1]))][:limit(40)]
    forgotten.sort(key=lambda name: (-len(dates[name]), -float(recipes[name]["rating"] or 0), name))
    forgotten = forgotten[:limit(5)]

    shown = {name for _, name in favorites} | set(forgotten)
    seasonal = [name for name, years in seasonal_years.items()
                if years and name in recipes and name not in shown and name not in upcoming
                and (today - dates[name][-1]).days > 20]
    seasonal.sort(key=lambda name: (-len(seasonal_years[name]), -len(dates[name]), -dates[name][-1].toordinal(), name))

    pairs = collections.Counter()
    for _, day_items in itertools.groupby(meals, key=lambda item: item["day"]):
        pairs.update(itertools.combinations(sorted({item["name"] for item in day_items}), 2))
    pairs = [(pair, count) for pair, count in sorted(pairs.items(), key=lambda p: (-p[1], p[0])) if count >= 3]

    planned = {item["name"] for item in items} | set(NIGHT_TYPES) | {STAPLES}
    untried = [r for r in recipe_list if r["name"] not in planned]
    # New recipes are rarely rated, so alternate the highest rated with the newest
    newest = sorted(untried, key=lambda r: r["created_date"], reverse=True)
    top_rated = sorted(newest, key=lambda r: float(r["rating"] or 0), reverse=True)
    untried = list({r["name"]: r for pair in zip(top_rated, newest) for r in pair}.values())

    recipe_columns = ["Min", "Rating", "Categories"]
    later = [f"{item['day']} {item['name']}" for item in future if item["day"] > last_day]
    first_day = history[0]["day"] if history else today
    staples = recipes.get(STAPLES, {}).get("ingredients") or "None listed."
    sections = [
        f"# Meal planning brief, {today:%A} {today}",
        f"History runs from {first_day} to today. Weeks run Tuesday to Monday, and shopping is on Tuesday. "
        "\"Unknown\" means no meal type was recorded. Min is prep plus cook time; + means only one of them is known. "
        "? means unknown. Night types (dine out, takeout, leftovers) aren't counted as recipes.",
        f"Weekly staples, bought anyway: {staples}",
        "## 1. Already planned, next 21 days",
        plan_by_week([item for item in future if item["day"] <= last_day]),
        *(["Later: " + "; ".join(later[:10])] if later else []),
        "## 2. Last 21 days, avoid repeating",
        plan_by_week([item for item in history if (today - item["day"]).days < 21]),
        "## 3. Weekday pattern",
        "Nights of each type out of all such weekdays. Cook min is the median of each day's longest dish. "
        "Dinners and unknown meals only.",
        weekday_section(history, recipes, today),
        "## 4. Category mix",
        category_section(meals, recipes, today),
        "## 5. Favorites due again",
        "Due is days since last planned divided by the usual gap. Above 1 is overdue.",
        table(["Recipe", "Due", "Times", "Last", *recipe_columns],
              [f"{cell(name)} | {score:.1f} | {len(dates[name])} | {dates[name][-1]} | {describe(recipes[name])}"
               for score, name in favorites]),
        "### Forgotten favorites",
        "Once regulars, but not planned for 18 months or more. Consider bringing one back now and then.",
        table(["Recipe", "Times", "Last", *recipe_columns],
              [f"{cell(name)} | {len(dates[name])} | {dates[name][-1]} | {describe(recipes[name])}"
               for name in forgotten]),
        "## 6. Seasonal, planned around now in past years",
        "Years is how many past years it was planned within 45 days of this date. Times is the total.",
        table(["Recipe", "Years", "Times", "Last", *recipe_columns],
              [f"{cell(name)} | {len(seasonal_years[name])} | {len(dates[name])} | {dates[name][-1]} | {describe(recipes[name])}"
               for name in seasonal[:limit(20)]]),
        "## 7. Common pairings, same day",
        "\n".join(f"- {count}x {a} + {b}" for (a, b), count in pairs[:limit(20)]) or "None.",
        f"## 8. Untried, not planned since {first_day}",
        "Alternates the highest rated with the newest.",
        table(["Recipe", "Added", *recipe_columns],
              [f"{cell(r['name'])} | {r['created_date'] or '?'} | {describe(r)}" for r in untried[:limit(25)]]),
    ]
    return "\n\n".join(sections) + "\n"


def save_brief(today):
    """Write the meal planning brief, shortening its lists if needed to fit the size limit."""
    plan = read_csv(MEAL_PLAN_FILE)
    recipe_list = read_csv(RECIPES_FILE)
    for percent in range(100, 0, -5):
        brief = build_brief(plan, recipe_list, today, percent / 100)
        if len(brief) <= BRIEF_MAX_CHARS:
            break

    data = brief.encode("utf-8")
    replace_file(BRIEF_FILE, data)
    print(f"Wrote {BRIEF_FILE}: {len(data):,} bytes, {len(brief):,} characters, "
          f"about {math.ceil(len(brief) / CHARS_PER_TOKEN):,} tokens.")
    if percent < 100:
        print(f"The suggestion lists were cut to {percent}% of their usual length to fit.")
    if len(brief) > BRIEF_MAX_CHARS:
        print("Warning: the brief is still over the size limit.")


if __name__ == "__main__":
    # Escape anything the terminal can't show, such as emoji, instead of crashing
    sys.stdout.reconfigure(errors="backslashreplace")

    config = get_config()

    if config["plan_brief"]:
        save_brief(date.today())
        sys.exit()

    req = create_session()

    base_url = config['base_url']
    user = config["username"]
    token = login(base_url, user, config["password"], req)
    headers = {'Authorization': token}

    recipe_list_response = req.get(f'{base_url}mealboard/recipeitems/{user}', headers=headers,
                                   timeout=REQUEST_TIMEOUT)
    check_response(recipe_list_response, "Unable to retrieve recipes:")
    
    recipe_list = recipe_list_response.json()  # Parse the JSON response to a native Python object

    os.makedirs(OUTPUT_DIR, exist_ok=True)  # Ensure the directory exists
    state = load_state(STATE_FILE)
    to_download = [r for r in recipe_list if config["full"] or needs_download(r, state)]
    print(f"{len(recipe_list)} recipes found, {len(to_download)} to download.")

    if to_download:
        save_recipes(to_download, state, base_url, user, token, req)

    if config["images"]:
        save_images([r['name'] for r in recipe_list], retry_failed=config["full"])

    meal_plan = save_meal_plan(base_url, user, token, req)
    recipes = recipe_rows([r['name'] for r in recipe_list])
    if write_csv(RECIPES_FILE, RECIPE_COLUMNS, recipes):
        print(f"Recipe summary: {len(recipes)} rows.")
    if meal_plan:
        print_unmatched(meal_plan, recipes)

    if os.path.exists(MEAL_PLAN_FILE) and os.path.exists(RECIPES_FILE):
        if meal_plan is None:
            print("Warning: the brief uses the last saved meal plan, which may be out of date.")
        try:
            save_brief(date.today())
        except (OSError, KeyError, ValueError) as e:
            print(f"Warning: couldn't write the brief ({type(e).__name__}).")

    print_problems(check_recipes([r['name'] for r in recipe_list]))
