import os
import re
import sys
import json
import time
import glob
import shutil
import logging
import threading
import urllib.parse
import urllib.request
from logging.handlers import RotatingFileHandler

import schedule
from flask import Flask, render_template, request, redirect, url_for
from playwright.sync_api import sync_playwright
import yt_dlp

import media_fix

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
# Runtime data (series list and log) lives outside the code so the repo stays clean
DATA_DIR = os.environ.get("PAD_DATA_DIR", APP_DIR)
DATABASE_FILE = os.path.join(DATA_DIR, "active_series.json")
LOG_FILE = os.path.join(DATA_DIR, "pad.log")
STATUS_FILE = os.path.join(DATA_DIR, "series_status.json")

# Notifications (ntfy) and Plex: configured with environment variables, all optional
NTFY_URL = os.environ.get("NTFY_URL", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
PLEX_URL = os.environ.get("PLEX_URL", "").rstrip("/")
PLEX_TOKEN = os.environ.get("PLEX_TOKEN", "")
PLEX_SECTION_ID = os.environ.get("PLEX_SECTION_ID", "")
PLEX_LIBRARY_PATH = os.environ.get("PLEX_LIBRARY_PATH", "").rstrip("/")

DOWNLOAD_ATTEMPTS = 1  # download_episode already falls back to every video server of the page

os.makedirs(DATA_DIR, exist_ok=True)

# Log to stdout and to a rotating file (3 x 1 MB)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"),
        logging.StreamHandler(sys.stdout)
    ]
)

is_running = False
job_lock = threading.Lock()
# Problems already reported, so each one is notified once and not on every check
notified_problems = set()

app = Flask(__name__)


def load_config():
    """Loads config.json or returns default configuration."""
    default_config = {
        "download_dir": "/downloads",
        "temp_dir": "/temp",
        "check_schedules": ["08:00", "20:00"],
        "show_browser": False,
        "min_free_gb": 20
    }

    if not os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(default_config, f, indent=4, ensure_ascii=False)
        return default_config

    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    for key, value in default_config.items():
        data.setdefault(key, value)
    return data


def load_series():
    """Loads active series list from database file."""
    if os.path.exists(DATABASE_FILE):
        with open(DATABASE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def write_json_atomic(path, data):
    """Writes JSON to a temp file, then renames it, so a crash never leaves a half-written file."""
    tmp_file = path + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    os.replace(tmp_file, path)


def save_series(series_dict):
    """Saves active series list."""
    write_json_atomic(DATABASE_FILE, series_dict)


def load_status():
    """Loads the per-series status (last check, episode counts, last download, problem)."""
    if os.path.exists(STATUS_FILE):
        try:
            with open(STATUS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}
    return {}


def save_status(status):
    write_json_atomic(STATUS_FILE, status)


def remove_status(url):
    status = load_status()
    if status.pop(url, None) is not None:
        save_status(status)


def sanitize_filename(name):
    """Removes invalid filesystem characters."""
    return re.sub(r'[\\/*?:"<>|]', "", name).strip()


def get_local_episodes(target_dir, clean_name):
    """Checks which episode files already exist in target directory."""
    existing = set()
    if not os.path.exists(target_dir):
        return existing

    pattern = re.compile(
        rf'^{re.escape(clean_name)}(?:\s+-\s+E|\s+)(\d+)\.mp4$',
        re.IGNORECASE
    )

    for filename in os.listdir(target_dir):
        match = pattern.match(filename)
        if match:
            existing.add(int(match.group(1)))
    return existing


def notify(title, message, priority=3, tags=None):
    """Sends a push notification through ntfy. Never raises: a failed alert must not stop downloads."""
    if not NTFY_TOPIC:
        return
    payload = {"topic": NTFY_TOPIC, "title": title, "message": message, "priority": priority}
    if tags:
        payload["tags"] = tags
    try:
        req = urllib.request.Request(
            NTFY_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        urllib.request.urlopen(req, timeout=15).close()
    except Exception as err:
        logging.warning(f"Notification failed: {err}")


def plex_scan(series_folder):
    """Asks Plex to scan only the folder of one series. Returns True on success."""
    if not (PLEX_URL and PLEX_TOKEN and PLEX_SECTION_ID and PLEX_LIBRARY_PATH):
        return False
    plex_path = f"{PLEX_LIBRARY_PATH}/{series_folder}"
    query = urllib.parse.urlencode({"path": plex_path})
    url = f"{PLEX_URL}/library/sections/{PLEX_SECTION_ID}/refresh?{query}"
    try:
        # Token in a header, not in the URL, so it never shows up in logs or errors
        req = urllib.request.Request(url, headers={"X-Plex-Token": PLEX_TOKEN})
        urllib.request.urlopen(req, timeout=15).close()
        logging.info(f"Plex scan requested for '{series_folder}'")
        return True
    except Exception as err:
        logging.warning(f"Plex scan failed for '{series_folder}': {err}")
        return False


def launch_browser(p, show=False):
    """Launches Chromium with headless container arguments."""
    args = [
        "--disable-blink-features=AutomationControlled",
        "--mute-audio",
        "--no-sandbox",
        "--disable-dev-shm-usage"
    ]
    return p.chromium.launch(headless=not show, args=args)


def check_status_and_latest_ep(page, series_url):
    """Inspects series page to determine state and total episodes."""
    page.goto(series_url, wait_until="domcontentloaded")
    time.sleep(2)

    for _ in range(50):  # bounded, in case the button never disappears
        try:
            view_more_button = page.locator("text='Ver más'").first
            if view_more_button.is_visible():
                view_more_button.click()
                time.sleep(1.5)
            else:
                break
        except Exception:
            break

    html = page.content()
    page_text = page.inner_text("body")

    is_completed = "Concluido" in page_text or "Finalizado" in page_text
    episode_candidates = [0]

    slug = series_url.rstrip("/").split("/")[-1]
    episode_links = re.findall(rf'{re.escape(slug)}/(\d+)/', html)
    if episode_links:
        episode_candidates.extend([int(e) for e in episode_links])

    latest_match = re.search(r'Último episodio:.*?- (\d+)', page_text, re.IGNORECASE)
    if latest_match:
        episode_candidates.append(int(latest_match.group(1)))

    if is_completed:
        total_episodes_match = re.search(r'Episodios:\s*(\d+)', page_text, re.IGNORECASE)
        if total_episodes_match and int(total_episodes_match.group(1)) > 0:
            episode_candidates.append(int(total_episodes_match.group(1)))

    range_matches = re.findall(r'Ep\s+\d+\s*-\s*(\d+)', page_text, re.IGNORECASE)
    if range_matches:
        episode_candidates.extend([int(e) for e in range_matches])

    return is_completed, max(episode_candidates)


def remove_partial_files(temp_dir, base_filename):
    """Deletes leftovers of a failed download (.part, fragments, unmerged streams)."""
    for path in glob.glob(os.path.join(glob.escape(temp_dir), glob.escape(base_filename) + ".*")):
        try:
            os.remove(path)
        except OSError:
            pass


SERVER_BUTTONS = "a.servers.btn-show"   # one button per video server on the episode page
STREAM_WAIT_SECONDS = 15
AD_HOSTS = ("doubleclick", "googlesyndication", "imasdk")


def detect_stream(page, episode_url, server_index):
    """Selects one video server on the episode page and waits for its video stream request.
    Returns (stream_url, referer) or (None, None). Index 0 is the server the page opens with."""
    detected = {"url": None, "referer": episode_url}

    def intercept_request(request):
        url = request.url.lower()
        if (".m3u8" in url or ".mp4" in url) and not detected["url"]:
            if not any(ad in url for ad in AD_HOSTS):
                detected["url"] = request.url
                detected["referer"] = request.headers.get("referer", episode_url)

    page.on("request", intercept_request)
    try:
        if server_index > 0:
            page.locator(SERVER_BUTTONS).nth(server_index).click()
        time.sleep(3)

        if not detected["url"]:
            try:  # most players only start loading the video after a click
                box = page.locator("iframe").first.bounding_box()
                if box:
                    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            except Exception:
                pass

        waited = 0
        while not detected["url"] and waited < STREAM_WAIT_SECONDS:
            time.sleep(1)
            waited += 1
    finally:
        page.remove_listener("request", intercept_request)
    return detected["url"], detected["referer"]


def download_episode(page, series_url, episode_num, target_dir, temp_dir, series_name):
    """Tries each video server of the episode in page order until one stream downloads."""
    episode_url = f"{series_url.rstrip('/')}/{episode_num}/"
    base_filename = f"{series_name} {episode_num:02d}"

    os.makedirs(temp_dir, exist_ok=True)
    os.makedirs(target_dir, exist_ok=True)

    temp_template = os.path.join(temp_dir, f"{base_filename}.%(ext)s")
    temp_mp4 = os.path.join(temp_dir, f"{base_filename}.mp4")
    final_mp4 = os.path.join(target_dir, f"{base_filename}.mp4")

    logging.info(f"Opening Episode {episode_num:02d}: {episode_url}")
    page.goto(episode_url, wait_until="domcontentloaded")
    buttons = page.locator(SERVER_BUTTONS)
    server_names = [name.strip() for name in buttons.all_inner_texts()] or ["default"]
    user_agent = page.evaluate("() => navigator.userAgent")

    for index, server in enumerate(server_names):
        try:
            stream_url, referer = detect_stream(page, episode_url, index)
        except Exception as err:
            logging.warning(f"Episode {episode_num:02d}: server {server} could not be opened: {err}")
            continue
        if not stream_url:
            logging.info(f"Episode {episode_num:02d}: no stream on server {server}, trying the next one.")
            continue

        logging.info(f"Stream detected on server {server}: {stream_url[:75]}...")
        ydl_opts = {
            'outtmpl': temp_template,
            'merge_output_format': 'mp4',
            'http_headers': {
                'Referer': referer,
                'User-Agent': user_agent
            },
            'concurrent_fragment_downloads': 4,
            'quiet': True,
            'noprogress': True   # no progress bars in the container log
        }
        try:
            logging.info(f"Downloading to temp directory: {temp_mp4}")
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([stream_url])

            if os.path.exists(temp_mp4):
                if media_fix.is_disguised(temp_mp4):
                    # Segments disguised as PNG images (Tengu): Plex cannot play the file as it is
                    images, seconds = media_fix.repair_file(temp_mp4)
                    logging.info(f"Episode {episode_num:02d}: removed {images} fake images from the video "
                                 f"({seconds / 60:.1f} min)")
                logging.info(f"Moving file to final location: {final_mp4}")
                shutil.move(temp_mp4, final_mp4)
                logging.info(f"Episode {episode_num:02d} completed successfully from server {server}: {final_mp4}")
                return True
            logging.error(f"File not found in temp folder: {temp_mp4}")
        except Exception as err:
            logging.error(f"Download/move error on episode {episode_num:02d} (server {server}): {err}")
        finally:
            remove_partial_files(temp_dir, base_filename)

    logging.warning(f"Video stream not detected for episode {episode_num:02d} on any server "
                    f"({', '.join(server_names)}).")
    return False


def free_space_problem(config):
    """Returns a short description if the download or temp folder is below min_free_gb, else None.
    The text has no paths: it goes into notifications."""
    min_gb = float(config.get("min_free_gb", 20))
    folders = (("Anime folder", config["download_dir"]), ("Temp folder (NAS system disk)", config["temp_dir"]))
    for label, folder in folders:
        os.makedirs(folder, exist_ok=True)
        free_gb = shutil.disk_usage(folder).free / 1e9
        if free_gb < min_gb:
            return f"{label} has {free_gb:.0f} GB free (minimum {min_gb:.0f} GB)"
    return None


def process_series(p, series_url, series_name, config):
    """Checks one series and downloads missing episodes. Returns a dict with:
    completed (finished airing and fully downloaded), downloaded and failed episode lists,
    status, published and local episode counts, and site_problem / space_problem texts."""
    download_dir = config["download_dir"]
    clean_name = sanitize_filename(series_name)
    target_dir = os.path.join(download_dir, clean_name)
    temp_dir = config["temp_dir"]
    result = {"name": clean_name, "completed": False, "downloaded": [], "failed": [],
              "status": None, "published": 0, "local": 0, "site_problem": None, "space_problem": None}

    os.makedirs(target_dir, exist_ok=True)
    logging.info(f"Checking series '{clean_name}' at {target_dir}")

    browser = launch_browser(p, show=config.get("show_browser", False))
    try:
        context = browser.new_context(viewport={"width": 1280, "height": 720})
        page = context.new_page()

        is_completed, latest_ep = check_status_and_latest_ep(page, series_url)
        local_episodes = get_local_episodes(target_dir, clean_name)
        all_published = set(range(1, latest_ep + 1))
        missing_episodes = sorted(all_published - local_episodes)

        status_str = "Completed" if is_completed else "Airing"
        result.update(status=status_str, published=latest_ep)
        logging.info(f"Status: {status_str} | Published: {latest_ep} | Local: {sorted(local_episodes)} | Missing: {missing_episodes}")

        if latest_ep == 0:
            # Nothing could be read: the series page probably changed or did not load
            result["site_problem"] = "no episodes found on the site (the page may have changed)"
            logging.warning(f"No episodes found for '{clean_name}': the site page may have changed.")

        for ep in missing_episodes:
            problem = free_space_problem(config)
            if problem:
                result["space_problem"] = problem
                logging.warning(f"Not enough free space, downloads paused: {problem}")
                break
            success = False
            for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
                if attempt > 1:
                    logging.info(f"Retrying episode {ep:02d} (attempt {attempt} of {DOWNLOAD_ATTEMPTS})")
                    time.sleep(5)
                success = download_episode(page, series_url, ep, target_dir, temp_dir, clean_name)
                if success:
                    break
            (result["downloaded"] if success else result["failed"]).append(ep)

        result["local"] = len(local_episodes) + len(result["downloaded"])
        result["completed"] = (is_completed and latest_ep > 0 and not result["failed"]
                               and not result["space_problem"])
    finally:
        browser.close()
    return result


def episode_label(name, episodes):
    return f"{name} " + ", ".join(f"{ep:02d}" for ep in episodes)


def new_problem(key):
    """True the first time a problem is seen; False while it is still the same, already notified problem."""
    if key in notified_problems:
        return False
    notified_problems.add(key)
    return True


def report_results(results, series_errors):
    """Requests Plex scans and sends at most two notifications: new episodes and new problems.
    series_errors is a list of (url, name, error type) for series whose check failed."""
    new_lines, problem_lines, plex_failed = [], [], []

    for url, res in results.items():
        if res["downloaded"]:
            new_lines.append(episode_label(res["name"], res["downloaded"]))
            if PLEX_URL and not plex_scan(res["name"]):
                plex_failed.append(res["name"])
        # Solved problems are forgotten, so they are notified again if they come back
        for ep in res["downloaded"]:
            notified_problems.discard(("episode", url, ep))
        notified_problems.discard(("error", url))
        if not res["site_problem"]:
            notified_problems.discard(("site", url))

        newly_failed = [ep for ep in res["failed"] if new_problem(("episode", url, ep))]
        if newly_failed:
            problem_lines.append(episode_label(res["name"], newly_failed) + " failed to download")
        if res["site_problem"] and new_problem(("site", url)):
            problem_lines.append(f"{res['name']}: {res['site_problem']}")

    for url, name, err in series_errors:
        if new_problem(("error", url)):
            problem_lines.append(f"{name}: check failed ({err})")

    space = next((r["space_problem"] for r in results.values() if r["space_problem"]), None)
    if space:
        if new_problem(("space",)):
            problem_lines.append(f"{space}. Downloads are paused until there is space.")
    else:
        notified_problems.discard(("space",))

    if new_lines:
        count = sum(len(r["downloaded"]) for r in results.values())
        message = "\n".join(new_lines)
        if plex_failed:
            message += "\nPlex scan failed; Plex will pick them up on its hourly scan."
        notify(f"PAD: {count} new episode{'s' if count != 1 else ''}", message, tags=["tv"])

    if problem_lines:
        message = "\n".join(problem_lines) + "\nPending episodes are retried on every check."
        notify("PAD: problems", message, priority=4, tags=["warning"])


def update_status(url, res=None, error=None):
    """Saves the per-series status shown on the web page."""
    status = load_status()
    entry = status.get(url, {})
    entry["last_check"] = time.strftime("%Y-%m-%d %H:%M")
    if res:
        entry.update(status=res["status"], published=res["published"], local=res["local"])
        if res["downloaded"]:
            entry["last_download"] = entry["last_check"]
            entry["last_episode"] = max(res["downloaded"])
        problems = [res["site_problem"], res["space_problem"]]
        if res["failed"]:
            problems.append("failed: " + ", ".join(f"{ep:02d}" for ep in res["failed"]))
        entry["problem"] = "; ".join(p for p in problems if p) or None
    else:
        entry["problem"] = f"check failed ({error})"
    status[url] = entry
    save_status(status)


def run_full_check():
    """Worker routine that checks all tracked series. Only one check runs at a time."""
    global is_running
    if not job_lock.acquire(blocking=False):
        logging.info("A check is already running; skipping this one.")
        return
    is_running = True
    try:
        logging.info("Starting global check...")
        config = load_config()
        active_series = load_series()

        if not active_series:
            logging.info("No active series pending review.")
            return

        # Leftovers of an interrupted run (container restart, crash); never the download folder
        if os.path.abspath(config["temp_dir"]) != os.path.abspath(config["download_dir"]):
            shutil.rmtree(config["temp_dir"], ignore_errors=True)

        results, series_errors = {}, []
        with sync_playwright() as p:
            for url, name in list(active_series.items()):
                logging.info(f"--- Processing: {name} ---")
                try:
                    res = process_series(p, url, name, config)
                except Exception as err:
                    # One broken series must not stop the others
                    logging.error(f"Error checking series '{name}': {err}")
                    series_errors.append((url, sanitize_filename(name), type(err).__name__))
                    update_status(url, error=type(err).__name__)
                    continue
                results[url] = res
                update_status(url, res)
                if res["completed"]:
                    logging.info(f"Series '{name}' is completed and fully downloaded. Removing from tracking.")
                    current = load_series()  # re-read: the list may have changed from the web UI
                    current.pop(url, None)
                    save_series(current)
                    remove_status(url)

        report_results(results, series_errors)
        logging.info("Global check finished successfully.")
    except Exception as e:
        logging.error(f"Unexpected error during global check: {e}")
        notify("PAD: check failed", f"The check stopped with an unexpected error ({type(e).__name__}).",
               priority=4, tags=["rotating_light"])
    finally:
        is_running = False
        job_lock.release()


def start_check_thread():
    threading.Thread(target=run_full_check, daemon=True).start()


def scheduler_loop(schedules):
    """Background scheduler thread running checks at configured intervals."""
    for sched_time in schedules:
        schedule.every().day.at(sched_time).do(start_check_thread)
        logging.info(f"Scheduled automated check daily at {sched_time}")

    while True:
        schedule.run_pending()
        time.sleep(30)


@app.route("/")
def index():
    series = load_series()
    log_content = ""
    if os.path.exists(LOG_FILE):
        try:
            with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
                log_content = "".join(lines[-150:])  # Show latest 150 lines
        except Exception:
            log_content = "Failed to load log file."
    else:
        log_content = "No logs recorded yet."

    message = request.args.get("message")
    schedules = " & ".join(load_config().get("check_schedules", []))
    return render_template("index.html", series=series, status=load_status(), logs=log_content,
                           is_running=is_running, message=message, schedules=schedules)


@app.route("/add", methods=["POST"])
def add_series():
    name = request.form.get("name", "").strip()
    url = request.form.get("url", "").strip()

    if name and url:
        series = load_series()
        series[url] = name
        save_series(series)
        logging.info(f"Added series: '{name}' ({url})")
        # Trigger background check for newly added series
        if not is_running:
            start_check_thread()
        return redirect(url_for("index", message=f"Added '{name}'. Check started in background."))

    return redirect(url_for("index", message="Error: Both name and URL are required."))


@app.route("/delete", methods=["POST"])
def delete_series():
    url = request.form.get("url")
    if url:
        series = load_series()
        if url in series:
            removed_name = series.pop(url)
            save_series(series)
            remove_status(url)
            logging.info(f"Removed series: '{removed_name}' ({url})")
            return redirect(url_for("index", message=f"Removed '{removed_name}'."))

    return redirect(url_for("index"))


@app.route("/run-check", methods=["POST"])
def trigger_check():
    if not is_running:
        start_check_thread()
        return redirect(url_for("index", message="Manual check initiated."))
    return redirect(url_for("index", message="A check is already running."))


@app.route("/test-notification", methods=["POST"])
def test_notification():
    if not NTFY_TOPIC:
        return redirect(url_for("index", message="Notifications are off: NTFY_TOPIC is not set."))
    notify("PAD: test", "Notifications from PAD work.", tags=["white_check_mark"])
    return redirect(url_for("index", message="Test notification sent."))


if __name__ == "__main__":
    logging.info(f"Notifications: {'on' if NTFY_TOPIC else 'off'} | "
                 f"Plex scan: {'on' if PLEX_URL and PLEX_TOKEN and PLEX_SECTION_ID and PLEX_LIBRARY_PATH else 'off'}")
    # Start scheduler daemon thread
    t = threading.Thread(target=scheduler_loop, args=(load_config().get("check_schedules", ["08:00", "20:00"]),),
                         daemon=True)
    t.start()

    # Start Flask Web Interface
    app.run(host="0.0.0.0", port=5000)
