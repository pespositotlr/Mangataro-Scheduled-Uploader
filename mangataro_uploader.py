import requests
import json
import os
import zipfile
import re
import tempfile
import argparse
import decimal
import tomllib
import time
import pytz
from pathlib import Path
from bs4 import BeautifulSoup
from rich.progress import Progress, BarColumn, DownloadColumn, TextColumn
from requests_toolbelt import MultipartEncoder, MultipartEncoderMonitor
from datetime import datetime

# --- Config & Helpers ---
def load_config(file_path="config.toml"):
    with open(file_path, "rb") as f:
        return tomllib.load(f)
        
def get_session():
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    return session

def get_manga_id(session, manga_name):
    if os.path.exists("series_map.json"):
        with open("series_map.json", "r") as f:
            mapping = json.load(f)
            if manga_name in mapping: return mapping[manga_name]

    print(f"Searching for ID for {manga_name}...")
    res = session.get(f"https://hub.mangataro.org/chapters/search-manga?search={manga_name}&limit=1")
    manga_id = int(res.json()["data"][0]["ID"])
    
    mapping = {}
    if os.path.exists("series_map.json"):
        with open("series_map.json", "r") as f: mapping = json.load(f)
    mapping[manga_name] = manga_id
    with open("series_map.json", "w") as f: json.dump(mapping, f)
    return manga_id

def find_chapter_id(session, manga_id, chapter_number):
    url = f"https://hub.mangataro.org/chapters?manga_id={manga_id}&search={chapter_number}"
    res = session.get(url)
    soup = BeautifulSoup(res.text, 'html.parser')
    
    # Exact match on the chapter-number cell (like get_chapter_url). A substring match on the whole row
    # matched chapter 8's row for chapter "1" (its ID or date contains a 1) and overwrote the wrong chapter.
    for row in soup.select('table.table tbody tr'):
        ch_div = row.select_one('td div.font-mono')
        if ch_div and str(float(chapter_number)).rstrip('0').rstrip('.') == ch_div.get_text().strip():
            edit_link = row.find('a', title='Edit')
            if edit_link and edit_link.has_attr('href'):
                return int(edit_link['href'].split('/')[-1])
    return None
    
def get_chapter_url(session, manga_id, chapter_number):
    url = f"https://hub.mangataro.org/chapters?manga_id={manga_id}&search={chapter_number}"
    res = session.get(url)
    soup = BeautifulSoup(res.text, 'html.parser')
    
    # Locate the row that matches the chapter number
    for row in soup.select('table.table tbody tr'):
        # Check if the row contains the correct chapter number
        ch_div = row.select_one('td div.font-mono')
        if ch_div and str(float(chapter_number)).rstrip('0').rstrip('.') == ch_div.get_text().strip():
            # Find the "View" link (the one with the external link icon/title='View')
            view_link = row.find('a', title='View')
            if view_link and view_link.has_attr('href'):
                return view_link['href']
    return None
    
def natural_sort_key(s):
    return [int(text) if text.isdigit() else text.lower() for text in re.split('([0-9]+)', s)]


# --- Upload verification helpers ---
IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp'}

# The site cuts the connection on uploads over about 100 MB.
MAX_UPLOAD_BYTES = 99_000_000

def shrink_zip(zip_path, limit=MAX_UPLOAD_BYTES):
    """
    Return zip_path as is if it is under the limit. Otherwise write a temporary
    copy whose biggest pages (normally the wide color cover) are scaled down,
    just enough to fit, and return that path. The original is never changed.
    """
    size = os.path.getsize(zip_path)
    if size <= limit:
        return zip_path
    import io
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    print(f"ZIP is {size/1e6:.1f} MB (limit {limit/1e6:.0f} MB). Making a smaller copy for this site...")
    excess = size - limit
    smaller = {}
    with zipfile.ZipFile(zip_path) as zf:
        pages = [i for i in zf.infolist()
                 if i.filename.lower().endswith(('.png', '.jpg', '.jpeg', '.webp'))]
        for info in sorted(pages, key=lambda i: i.file_size, reverse=True):
            if excess <= 0:
                break
            img = Image.open(io.BytesIO(zf.read(info)))
            fmt, icc = img.format, img.info.get('icc_profile')
            if img.mode not in ('L', 'RGB'):
                img = img.convert('RGB')
            scale = max(0.6, (max(info.file_size - excess, 0) / info.file_size) ** 0.5 * 0.97)
            new_size = (round(img.width * scale), round(img.height * scale))
            out = io.BytesIO()
            opts = {'compress_level': 9} if fmt == 'PNG' else {'quality': 95}
            if icc:
                opts['icc_profile'] = icc
            img.resize(new_size, Image.LANCZOS).save(out, fmt, **opts)
            data = out.getvalue()
            if len(data) < info.file_size:
                smaller[info.filename] = data
                excess -= info.compress_size - len(data)
                print(f"  {os.path.basename(info.filename)}: {img.width}x{img.height} -> "
                      f"{new_size[0]}x{new_size[1]}, {info.file_size/1e6:.1f} -> {len(data)/1e6:.1f} MB")
        copy_path = os.path.join(tempfile.mkdtemp(), os.path.basename(zip_path))
        with zipfile.ZipFile(copy_path, 'w', zipfile.ZIP_DEFLATED) as out_zip:
            for info in zf.infolist():
                out_zip.writestr(info.filename, smaller.get(info.filename) or zf.read(info))
    print(f"  Copy is {os.path.getsize(copy_path)/1e6:.1f} MB.")
    return copy_path

def count_images_in_zip(zip_path):
    """Count how many image files are inside the zip being uploaded."""
    with zipfile.ZipFile(zip_path) as zf:
        return sum(
            1 for name in zf.namelist()
            if not name.endswith('/')
            and os.path.splitext(name)[1].lower() in IMAGE_EXTS
        )

def count_existing_images(session, chapter_id):
    """
    Fetch the chapter edit page and count how many images are currently
    attached, by counting <img> tags inside the #existing-images container.
    Returns None if the container can't be found (e.g. page structure
    changed, or the request failed) -- callers should treat None as
    "can't verify" rather than "zero images".
    """
    edit_url = f"https://hub.mangataro.org/chapters/edit/{chapter_id}"
    try:
        res = session.get(edit_url, timeout=30)
    except Exception:
        return None
    soup = BeautifulSoup(res.text, 'html.parser')
    container = soup.find('div', id='existing-images')
    if container is None:
        return None
    return len(container.find_all('img'))


# --- Cloudflare 5xx-aware retry helper ---
CF_TIMEOUT_CODES = {502, 503, 504, 520, 521, 522, 524}

def post_with_cf_retry(session, url, build_monitor_fn, task_label,
                        success_check_fn=None, max_attempts=3,
                        backoff_seconds=20, flat_backoff=False, timeout=600):
    """
    POST a large multipart upload with Cloudflare-timeout-aware retries.

    A 524 (or other 5xx from Cloudflare's edge) does NOT necessarily mean
    the upload failed -- it usually means the origin server was still
    processing the file (resizing pages, etc.) after Cloudflare's own
    timeout window expired. The bytes likely made it through. Retrying
    blindly risks creating duplicate chapters or corrupting data.

    build_monitor_fn: zero-arg callable that returns a fresh
        MultipartEncoderMonitor (must be re-created each attempt since the
        underlying file handle gets consumed).
    success_check_fn: optional zero-arg callable that returns True if the
        upload can be confirmed to have succeeded server-side (e.g. by
        checking whether the chapter page now exists/updated). Called after
        a CF timeout, before deciding to retry.
    flat_backoff: if True, wait exactly backoff_seconds between every
        attempt instead of escalating (backoff_seconds * attempt_number).
        Useful for --retry mode, where we just want to poll at a steady
        interval rather than back off aggressively.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            monitor = build_monitor_fn()
            with Progress(
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                DownloadColumn(),
                TextColumn("{task.percentage:>3.0f}%"),
            ) as progress:
                task = progress.add_task(task_label, total=monitor.len)
                monitor_with_cb = monitor
                # Re-wrap with progress callback
                def callback(m, _progress=progress, _task=task):
                    _progress.update(_task, completed=m.bytes_read)
                monitor.callback = callback

                res = session.post(
                    url,
                    data=monitor,
                    headers={'Content-Type': monitor.content_type},
                    timeout=timeout,
                )

            if res.status_code == 200:
                return res

            if res.status_code in CF_TIMEOUT_CODES:
                print(f"  Cloudflare returned {res.status_code} "
                      f"(origin likely still processing the upload).")
                if success_check_fn is not None:
                    print(f"  Polling for completion (checking every "
                          f"{backoff_seconds}s, up to {max_attempts} times)...")
                    if poll_for_success(success_check_fn,
                                         max_checks=max_attempts,
                                         interval=backoff_seconds):
                        print("  Confirmed: upload succeeded despite the "
                              "timeout response. Not retrying.")
                        return res  # caller should treat this as success
                    print("  Could not confirm success after polling; will retry upload.")
            else:
                print(f"  Attempt {attempt} failed (Status: {res.status_code})")

        except requests.exceptions.Timeout:
            print(f"  Attempt {attempt} timed out client-side after {timeout}s.")
        except Exception as e:
            print(f"  Attempt {attempt} failed with error: {e}")

        if attempt < max_attempts:
            wait = backoff_seconds if flat_backoff else backoff_seconds * attempt
            print(f"  Waiting {wait}s before retry {attempt + 1}/{max_attempts}...")
            time.sleep(wait)

    return res  # last response, whatever it was


def poll_for_success(success_check_fn, max_checks=10, interval=60):
    """
    Call success_check_fn() repeatedly, waiting `interval` seconds between
    checks, up to max_checks times. Returns True as soon as it reports
    success, False if it never does within the allotted checks.
    """
    for check_num in range(1, max_checks + 1):
        if success_check_fn():
            return True
        if check_num < max_checks:
            print(f"  Not yet confirmed ({check_num}/{max_checks}); "
                  f"waiting {interval}s before checking again...")
            time.sleep(interval)
    return False


# --- Branch 1: Update Existing ---
def upload_or_edit(session, zip_path, metadata, chapter_id,
                    manga_id=None, chapter_number=None,
                    max_attempts=3, backoff_seconds=20, flat_backoff=False):
    url = f"https://hub.mangataro.org/chapters/update/{chapter_id}"
    expected_count = count_images_in_zip(zip_path)

    def build_monitor():
        edit_url = f"https://hub.mangataro.org/chapters/edit/{chapter_id}"
        res_page = session.get(edit_url, timeout=30)
        soup = BeautifulSoup(res_page.text, 'html.parser')
        token_element = soup.find('input', {'name': 'csrf_token'})
        if not token_element:
            raise RuntimeError("Could not fetch fresh CSRF token.")
        fresh_meta = dict(metadata)
        fresh_meta['csrf_token'] = token_element['value']

        f = open(zip_path, 'rb')
        fields = [(k, str(v)) for k, v in fresh_meta.items()]
        fields.append(('chapter_images[]', (os.path.basename(zip_path), f, 'application/zip')))
        encoder = MultipartEncoder(fields=fields)
        return MultipartEncoderMonitor(encoder, lambda m: None)

    def success_check():
        # We already deleted the old images before calling this function
        # (see main), so a nonzero/matching count here means the new
        # upload actually landed -- not just that the chapter still exists.
        actual = count_existing_images(session, chapter_id)
        if actual is None:
            print("  Could not read #existing-images container; can't verify.")
            return False
        print(f"  Verification: {actual}/{expected_count} images currently attached.")
        return actual >= expected_count

    return post_with_cf_retry(
        session, url, build_monitor, "Uploading ZIP file...",
        success_check_fn=success_check,
        max_attempts=max_attempts, backoff_seconds=backoff_seconds,
        flat_backoff=flat_backoff,
    )

# --- Branch 2: Store New ---
def store_single(session, zip_path, metadata, manga_id=None, chapter_number=None,
                  max_attempts=3, backoff_seconds=20, flat_backoff=False):
    url = "https://hub.mangataro.org/chapters/store-single"
    expected_count = count_images_in_zip(zip_path)

    def build_monitor():
        add_page = session.get("https://hub.mangataro.org/chapters/create", timeout=30)
        soup = BeautifulSoup(add_page.text, 'html.parser')
        token_element = soup.find('input', {'name': 'csrf_token'})
        if not token_element:
            raise RuntimeError("Could not fetch fresh CSRF token.")
        fresh_meta = dict(metadata)
        fresh_meta['csrf_token'] = token_element['value']

        f = open(zip_path, 'rb')
        fields = [(k, str(v)) for k, v in fresh_meta.items()]
        fields.append(('chapter_zip', (os.path.basename(zip_path), f, 'application/zip')))
        encoder = MultipartEncoder(fields=fields)
        return MultipartEncoderMonitor(encoder, lambda m: None)

    def success_check():
        # Unlike the edit branch, the chapter doesn't exist yet, so we first
        # need to resolve its new chapter_id before we can count its images.
        if manga_id is None or chapter_number is None:
            return False
        new_chapter_id = find_chapter_id(session, manga_id, chapter_number)
        if new_chapter_id is None:
            return False
        actual = count_existing_images(session, new_chapter_id)
        if actual is None:
            print("  Could not read #existing-images container; can't verify.")
            return False
        print(f"  Verification: {actual}/{expected_count} images currently attached.")
        return actual >= expected_count

    return post_with_cf_retry(
        session, url, build_monitor, "Uploading...",
        success_check_fn=success_check,
        max_attempts=max_attempts, backoff_seconds=backoff_seconds,
        flat_backoff=flat_backoff,
    )

def authenticate(session, email, password):
    res_get = session.get("https://hub.mangataro.org/")
    csrf_token = BeautifulSoup(res_get.text, 'html.parser').find('input', {'name': 'csrf_token'})['value']
    res_post = session.post("https://hub.mangataro.org/auth", data={'csrf_token': csrf_token, 'email': email, 'password': password})
    return res_post.status_code == 200

# --- Main Entry Point ---
if __name__ == "__main__":
    # 1. Load the config file
    config = load_config()
    
    # Access values from the config
    email = config['auth']['email']
    password = config['auth']['password']
    group_id = config['settings']['group_id']
    
    parser = argparse.ArgumentParser()
    parser.add_argument("manga_name")
    parser.add_argument("chapter_num", type=float)
    parser.add_argument("chapter_title")
    parser.add_argument("zip_path")
    parser.add_argument("--schedule", help="Schedule time (YYYY-MM-DD HH:MM:SS)", default=None)
    parser.add_argument("--retry", action="store_true",
                        help="On a Cloudflare timeout (524 etc), poll every 60s "
                             "up to 10 times to check if the upload actually "
                             "succeeded before deciding to re-upload")
    args = parser.parse_args()
    
    # --- NEW YORK SCHEDULING LOGIC ---
    if args.schedule:
        ny_tz = pytz.timezone('America/New_York')
        # Parse the input string into a datetime object
        try:
            # Try full format first
            target_dt_naive = datetime.strptime(args.schedule, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            # Fall back to shorter format
            target_dt_naive = datetime.strptime(args.schedule, "%Y-%m-%d %H:%M")
        # Localize the naive datetime to NY time
        target_dt_ny = ny_tz.localize(target_dt_naive)
        
        # Get current time in NY
        now_ny = datetime.now(ny_tz)
        
        wait_seconds = (target_dt_ny - now_ny).total_seconds()
        
        if wait_seconds > 0:
            print(f"Scheduled for {args.schedule} NY Time. Waiting {int(wait_seconds)} seconds...")
            time.sleep(wait_seconds)
        else:
            print("Scheduled time is in the past. Running immediately.")

    # --retry switches to a patient polling mode: up to 10 attempts, a flat
    # 60s wait between each, instead of the default 3 attempts with
    # escalating 20/40/60s backoff.
    if args.retry:
        retry_kwargs = dict(max_attempts=10, backoff_seconds=60, flat_backoff=True)
    else:
        retry_kwargs = dict(max_attempts=3, backoff_seconds=20, flat_backoff=False)

    # Before anything is deleted on the site.
    args.zip_path = shrink_zip(args.zip_path)

    session = get_session()
    if authenticate(session, email, password):
        manga_id = get_manga_id(session, args.manga_name)
        formatted_ch_num = int(args.chapter_num) if args.chapter_num.is_integer() else args.chapter_num
        ch_id = find_chapter_id(session, manga_id, formatted_ch_num)
        
        meta = {
            'manga_id': manga_id,
            'group_id': group_id,
            'chapter_number': formatted_ch_num, # Clean format
            'language': 'en',
            'chapter_title': args.chapter_title,
            'post_status': 'publish',
            'chapter_type': 'media'
        }

        if ch_id:
            print(f"Chapter {formatted_ch_num} exists (ID: {ch_id}). Updating...")
            session.get(f"https://hub.mangataro.org/chapters/delete-images/{ch_id}")
            res = upload_or_edit(session, args.zip_path, meta, ch_id,
                                  manga_id=manga_id, chapter_number=formatted_ch_num,
                                  **retry_kwargs)
        else:
            print(f"Chapter {args.chapter_num} not found. Creating new...")
            res = store_single(session, args.zip_path, meta,
                                manga_id=manga_id, chapter_number=formatted_ch_num,
                                **retry_kwargs)
        
        print(f"Final Status: {res.status_code}")
        
        if res.status_code == 200:
            chapter_url = get_chapter_url(session, manga_id, formatted_ch_num)
            if chapter_url:
                print(f"Upload Successful! View here: {chapter_url}")
            else:
                print("Upload successful, but could not retrieve the public URL.")
        else:
            print("Got an unsuccessful status. Did not retrieve upload URL.")
            print(f"{res.text}")