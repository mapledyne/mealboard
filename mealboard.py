"""Download all of the mealboard recipes."""
import base64
import requests
import sys
import re
import json
import hashlib
import os
import time
import argparse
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

    # Parse the command-line arguments
    args = parser.parse_args()

    # Command-line arguments take precedence over environment variables
    config = {
        "username": args.username or os.getenv("MEALBOARD_USERNAME", ""),
        "password": args.password or os.getenv("MEALBOARD_PASSWORD", ""),
        "base_url": args.base_url or os.getenv("MEALBOARD_BASE_URL", "https://server.mealboardapp.com/"),
        "full": args.full,
        "images": not args.no_images,
    }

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
        with open(recipe_path(name), encoding="utf-8") as recipe_file:
            source = (json.load(recipe_file).get("photo") or {}).get("url")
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


if __name__ == "__main__":
    config = get_config()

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
