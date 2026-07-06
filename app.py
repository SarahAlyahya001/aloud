import os
import re
import io
import asyncio
import hashlib
import logging
import tempfile
import threading
import warnings
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET
from flask import Flask, request, jsonify, send_file, send_from_directory
from curl_cffi.requests import AsyncSession
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
import edge_tts

# AO3 EPUBs contain XHTML internally. The lxml HTML parser handles them
# robustly (more forgiving of imperfect markup than strict XML), so we keep
# using it and silence BS4's "looks like XML" advisory.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__, static_folder="static", static_url_path="/static")

# Cap request bodies before Flask buffers them. 55 MB covers the 50 MB
# EPUB limit plus multipart overhead.
app.config["MAX_CONTENT_LENGTH"] = 55 * 1024 * 1024

# Cross-platform cache dir. /tmp on Linux (and inside the Docker container),
# %TEMP% on Windows for local dev. Override with AUDIO_CACHE_DIR.
_DEFAULT_CACHE_DIR = Path(tempfile.gettempdir()) / "aloud-audio-cache"
AUDIO_CACHE_DIR = Path(os.environ.get("AUDIO_CACHE_DIR", str(_DEFAULT_CACHE_DIR)))
AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)

# Keep the on-disk audio cache below this many MB (LRU eviction).
AUDIO_CACHE_MAX_MB = int(os.environ.get("AUDIO_CACHE_MAX_MB", "500"))

# Per-request safety bounds.
MAX_TTS_TEXT_LEN = 8000
TTS_TIMEOUT_SEC = 45
HTTP_TIMEOUT_SEC = 30

IMPERSONATE = "chrome120"

# Realistic browser headers — reduces bot-detection significantly.
# Sec-Fetch-Site is "none" because our server-to-AO3 request models a top-level
# address-bar navigation, not a same-origin one.
HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "DNT": "1",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

# Lock pool for coalescing concurrent identical TTS requests.
_TTS_LOCK_POOL = [threading.Lock() for _ in range(32)]

def _tts_lock_for(key: str) -> threading.Lock:
    return _TTS_LOCK_POOL[int(key[:8], 16) % len(_TTS_LOCK_POOL)]


def run_async(coro):
    """Run an async coroutine from a sync Flask handler with guaranteed cleanup.
    Each call gets a fresh event loop (gunicorn worker threads each have their
    own); pending tasks are cancelled before close so nothing leaks."""
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        try:
            pending = asyncio.all_tasks(loop)
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception:
            pass
        try:
            loop.close()
        finally:
            asyncio.set_event_loop(None)


def _evict_audio_cache(max_bytes: int) -> None:
    """Trim oldest .mp3 files until total cache size is under max_bytes."""
    try:
        entries = []
        total = 0
        for p in AUDIO_CACHE_DIR.iterdir():
            if not (p.is_file() and p.suffix == ".mp3"):
                continue
            try:
                s = p.stat()
            except OSError:
                continue
            entries.append((s.st_mtime, s.st_size, p))
            total += s.st_size
        if total <= max_bytes:
            return
        entries.sort(key=lambda x: x[0])  # oldest first
        for _mt, sz, p in entries:
            if total <= max_bytes:
                break
            try:
                p.unlink()
                total -= sz
            except OSError:
                pass
    except Exception as e:
        logger.warning(f"cache eviction failed: {e}")


def cache_key(text: str, voice: str) -> str:
    return hashlib.sha256(f"{voice}:{text}".encode()).hexdigest()


def extract_meta(soup) -> dict:
    meta = {}
    for kind in ["rating", "fandom", "relationship", "character", "freeform"]:
        tags = [a.get_text(strip=True) for a in soup.select(f"dd.{kind}.tags a")]
        if tags:
            meta[f"{kind}Tags"] = tags
    summary_tag = soup.select_one(".summary.module blockquote") or soup.select_one(".summary.module .userstuff")
    if summary_tag:
        paras = [p.get_text(" ", strip=True) for p in summary_tag.find_all("p")]
        if paras:
            meta["summary"] = "\n\n".join(p for p in paras if p)
        else:
            meta["summary"] = "\n".join(
                line.strip() for line in summary_tag.get_text("\n").splitlines() if line.strip()
            )
    for field, sel in [("wordCount", "dd.words"), ("chapterStat", "dd.chapters"), ("language", "dd.language"), ("status", "dd.status")]:
        el = soup.select_one(sel)
        if el:
            meta[field] = el.get_text(strip=True)
    return meta


def extract_paragraphs(soup_tag) -> list:
    paras = []
    for p in soup_tag.find_all("p"):
        text = p.get_text(" ", strip=True)
        if text:
            paras.append(text)
    if not paras:
        raw = soup_tag.get_text("\n", strip=True)
        for line in raw.split("\n"):
            line = line.strip()
            if line:
                paras.append(line)
    return paras


async def fetch_html(session: AsyncSession, url: str, retries: int = 3) -> str:
    """
    Fetch a URL with realistic headers, exponential backoff on 429,
    and multiple retries for Shields-up responses.
    """
    for attempt in range(retries):
        # Polite base delay that grows with each retry
        base_delay = 1.5 + attempt * 2.5
        await asyncio.sleep(base_delay)

        try:
            resp = await session.get(url, headers=HEADERS, allow_redirects=True, timeout=HTTP_TIMEOUT_SEC)
        except Exception as e:
            logger.warning(f"Request exception on attempt {attempt + 1}: {e}")
            if attempt < retries - 1:
                await asyncio.sleep(5 * (attempt + 1))
                continue
            raise IOError(f"Request failed: {e}")

        if resp.status_code == 429:
            wait = 30 * (attempt + 1)   # 30s → 60s → 90s
            logger.warning(f"429 rate-limit received. Waiting {wait}s (attempt {attempt + 1}/{retries})")
            await asyncio.sleep(wait)
            continue

        if resp.status_code == 200:
            if "Shields are up" in resp.text:
                if attempt < retries - 1:
                    logger.warning(f"AO3 shields up on attempt {attempt + 1}, retrying in 10s…")
                    await asyncio.sleep(10)
                    continue
                raise IOError("shields")
            return resp.text

        # Any other non-200 status
        if attempt < retries - 1:
            logger.warning(f"HTTP {resp.status_code} on attempt {attempt + 1}, retrying…")
            await asyncio.sleep(5 * (attempt + 1))
            continue

        raise IOError(str(resp.status_code))

    raise IOError("shields")


async def fetch_ao3(url: str) -> dict:
    # Extract the work ID directly so every AO3 URL form — bare work root,
    # chapter-specific link, "view_full_work=true", trailing slashes, fragments,
    # extra query params — collapses to the same canonical fetch URL.
    m = re.search(r"/works/(\d+)", url)
    if not m:
        raise ValueError("Not an AO3 work URL — expected /works/{id} somewhere in the link.")
    work_id = m.group(1)
    url = f"https://archiveofourown.org/works/{work_id}?view_adult=true"

    async with AsyncSession(impersonate=IMPERSONATE) as session:
        html = await fetch_html(session, url)

        # Small courtesy pause before any further requests
        await asyncio.sleep(2.0)

        soup = BeautifulSoup(html, "html.parser")

        if "Shields are up" in html:
            raise ValueError("AO3 is under maintenance or blocking automated access right now. Try again in a few minutes.")

        title_tag = soup.select_one("h2.title.heading")
        title = title_tag.get_text(strip=True) if title_tag else "Unknown Title"
        author_tag = soup.select_one("h3.byline.heading a")
        author = author_tag.get_text(strip=True) if author_tag else "Unknown Author"

        chapters = []

        chapter_options = soup.select("#selected_id option")
        if chapter_options:
            work_id_match = re.search(r"/works/(\d+)", url)
            if not work_id_match:
                raise ValueError("Could not parse work ID from URL.")
            work_id = work_id_match.group(1)

            chapter_links = [
                (
                    opt.get_text(strip=True),
                    f"https://archiveofourown.org/works/{work_id}/chapters/{opt.get('value', '').strip()}?view_adult=true"
                )
                for opt in chapter_options if opt.get("value", "").strip()
            ]

            # Sequential fetching (semaphore=1) to avoid triggering AO3 rate limits.
            # Concurrent bursts are the #1 cause of 429s on shared hosting IPs.
            sem = asyncio.Semaphore(1)

            async def fetch_chapter(ch_title: str, ch_url: str):
                async with sem:
                    # Randomized 1.5–4.5s pause between chapter fetches. AO3's
                    # rate limiter is sensitive; slower fetching means far
                    # fewer 429s.
                    await asyncio.sleep(1.5 + (hash(ch_url) % 8) * 0.4)
                    try:
                        ch_html = await fetch_html(session, ch_url)
                        ch_soup = BeautifulSoup(ch_html, "html.parser")
                        userstuff = ch_soup.select_one("div.userstuff")
                        if userstuff:
                            paras = extract_paragraphs(userstuff)
                            if paras:
                                return {"title": ch_title, "paragraphs": paras}
                    except Exception as e:
                        logger.warning(f"Chapter fetch failed {ch_url}: {e}")
                    return None

            results = await asyncio.gather(*[fetch_chapter(t, u) for t, u in chapter_links])

            # Retry pass: if some chapters failed but not all, AO3 was likely
            # rate-limiting transiently. Wait for the limiter to cool off,
            # then re-fetch just the failed ones once more.
            failed = [i for i, r in enumerate(results) if r is None]
            if failed and len(failed) < len(chapter_links):
                logger.info(f"Retrying {len(failed)} failed chapter(s) after cooldown")
                await asyncio.sleep(15)
                retry_results = await asyncio.gather(*[
                    fetch_chapter(chapter_links[i][0], chapter_links[i][1])
                    for i in failed
                ])
                for idx, result in zip(failed, retry_results):
                    if result is not None:
                        results[idx] = result

            # Anything still missing after the retry is a hard failure — better
            # loud than a story with a silent gap. ValueError so the message
            # reaches the user as-is.
            missing_titles = [chapter_links[i][0] for i, r in enumerate(results) if r is None]
            if missing_titles:
                raise ValueError(
                    f"Couldn't fetch {len(missing_titles)} of {len(chapter_links)} chapters "
                    f"(first missing: \"{missing_titles[0]}\"). AO3 is rate-limiting heavily — "
                    f"wait a minute and try again, or upload the EPUB from AO3 instead."
                )
            chapters = results
        else:
            # Single-chapter work — content is already on the page we fetched
            userstuff = soup.select_one("div.userstuff")
            if userstuff:
                paras = extract_paragraphs(userstuff)
                if paras:
                    chapters.append({"title": "Chapter 1", "paragraphs": paras})

        if not chapters:
            raise ValueError("No readable content found. The work may be members-only, deleted, or the URL is incorrect.")

        return {"title": title, "author": author, "chapters": chapters, "meta": extract_meta(soup)}


# ── EPUB ──────────────────────────────────────────────────────────────────────

MAX_EPUB_BYTES = 50 * 1024 * 1024  # 50 MB safety cap

# NCX titles that mean front/back matter, not actual story chapters
NCX_SKIP_TITLES = {
    "preface", "afterword", "author's note", "author note", "notes",
    "end notes", "end note", "dedication", "summary", "introduction",
    "epilogue note", "acknowledgements", "acknowledgments", "copyright",
}


def _epub_path(opf_dir: str, href: str) -> str:
    return "/".join(p for p in [opf_dir, href] if p)


def _read_xhtml(zf: zipfile.ZipFile, opf_dir: str, href: str):
    """Try reading an xhtml file with and without the opf_dir prefix."""
    for path in [_epub_path(opf_dir, href), href]:
        try:
            return zf.read(path).decode("utf-8", errors="replace")
        except KeyError:
            pass
    return None


def parse_epub(epub_bytes: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(epub_bytes)) as zf:
        # 1. Locate OPF via container.xml
        try:
            container_bytes = zf.read("META-INF/container.xml")
        except KeyError:
            raise ValueError("EPUB is missing META-INF/container.xml — not a valid EPUB.")
        try:
            container = ET.fromstring(container_bytes.decode("utf-8", errors="replace"))
        except ET.ParseError as e:
            raise ValueError(f"EPUB container.xml is malformed: {e}")
        ns_c = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
        rootfile = container.find(".//c:rootfile", ns_c)
        if rootfile is None or not rootfile.get("full-path"):
            raise ValueError("EPUB container.xml does not point to an OPF rootfile.")
        opf_path = rootfile.get("full-path", "")
        opf_dir = opf_path.rsplit("/", 1)[0] if "/" in opf_path else ""

        # 2. OPF metadata + manifest
        try:
            opf_raw = zf.read(opf_path)
        except KeyError:
            raise ValueError(f"EPUB rootfile {opf_path!r} not found inside archive.")
        try:
            opf = ET.fromstring(opf_raw.decode("utf-8", errors="replace"))
        except ET.ParseError as e:
            raise ValueError(f"EPUB OPF is malformed: {e}")
        OPF = "http://www.idpf.org/2007/opf"
        DC = "http://purl.org/dc/elements/1.1/"

        def dc(tag):
            el = opf.find(f".//{{{DC}}}{tag}")
            return (el.text or "").strip() if el is not None else ""

        title = dc("title") or "Unknown Title"
        author = dc("creator") or "Unknown Author"

        manifest = {item.get("id"): item.get("href", "")
                    for item in opf.findall(f".//{{{OPF}}}item")}
        spine_el = opf.find(f".//{{{OPF}}}spine")
        if spine_el is None:
            raise ValueError("EPUB OPF has no spine — cannot determine reading order.")

        # 3. Extract meta from OPF + preface XHTML
        import html as _html
        meta: dict = {}

        # Summary from dc:description (HTML-escaped in OPF)
        desc_el = opf.find(f".//{{{DC}}}description")
        if desc_el is not None and desc_el.text:
            desc_soup = BeautifulSoup(_html.unescape(desc_el.text), "lxml")
            paras = [p.get_text(" ", strip=True) for p in desc_soup.find_all("p")]
            meta["summary"] = "\n\n".join(p for p in paras if p) or desc_soup.get_text(" ", strip=True)

        # Preface XHTML — AO3 URL + structured tag sections
        SECTION_MAP = {
            "rating": "ratingTags",           "ratings": "ratingTags",
            "archive warning": "warningTags",  "archive warnings": "warningTags",
            "category": "categoryTags",        "categories": "categoryTags",
            "fandom": "fandomTags",            "fandoms": "fandomTags",
            "relationship": "relationshipTags","relationships": "relationshipTags",
            "character": "characterTags",      "characters": "characterTags",
            "additional tags": "freeformTags", "additional tag": "freeformTags",
        }
        toc_id_meta = spine_el.get("toc", "")
        preface_href = None
        if toc_id_meta and toc_id_meta in manifest:
            try:
                ncx_raw_meta = _read_xhtml(zf, opf_dir, manifest[toc_id_meta])
                ncx_meta = ET.fromstring(ncx_raw_meta)
                NCX_NS_META = "http://www.daisy.org/z3986/2005/ncx/"
                for np in ncx_meta.findall(f".//{{{NCX_NS_META}}}navPoint"):
                    lbl = np.find(f".//{{{NCX_NS_META}}}text")
                    src = np.find(f"{{{NCX_NS_META}}}content")
                    if lbl is not None and (lbl.text or "").strip().lower() == "preface" and src is not None:
                        preface_href = src.get("src", "").split("#")[0]
                        break
            except Exception:
                pass

        if preface_href:
            pref_html = _read_xhtml(zf, opf_dir, preface_href)
            if pref_html:
                psoup = BeautifulSoup(pref_html, "lxml")
                # AO3 URL: first link matching /works/DIGITS
                for a in psoup.find_all("a", href=re.compile(r"archiveofourown\.org/works/\d+")):
                    meta["ao3url"] = a["href"]
                    break
                # Structured tags: scan text lines for "Label:" then collect the
                # comma-separated values on the line immediately after
                lines = [l.strip() for l in psoup.get_text("\n").splitlines() if l.strip()]
                cur_key = None
                for line in lines:
                    key = line.rstrip(":").lower()
                    if key in SECTION_MAP:
                        cur_key = SECTION_MAP[key]
                        meta.setdefault(cur_key, [])
                    elif cur_key is not None:
                        tags = [t.strip() for t in line.split(",") if t.strip()]
                        if tags:
                            meta[cur_key].extend(tags)

        # 4. Parse NCX into two maps:
        #    ncx_chapter_map : href → display title  (real story chapters only)
        #    ncx_all_hrefs   : set of all hrefs in NCX (including front/back matter)
        ncx_chapter_map: dict[str, str] = {}
        ncx_all_hrefs: set[str] = set()
        toc_id = spine_el.get("toc", "")
        if toc_id and toc_id in manifest:
            try:
                ncx_raw = _read_xhtml(zf, opf_dir, manifest[toc_id])
                ncx = ET.fromstring(ncx_raw)
                NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"
                for np in ncx.findall(f".//{{{NCX_NS}}}navPoint"):
                    src_el = np.find(f"{{{NCX_NS}}}content")
                    lbl_el = np.find(f".//{{{NCX_NS}}}text")
                    if src_el is None or lbl_el is None:
                        continue
                    label = (lbl_el.text or "").strip()
                    src = src_el.get("src", "").split("#")[0]
                    ncx_all_hrefs.add(src)
                    if label.lower() not in NCX_SKIP_TITLES:
                        ncx_chapter_map[src] = label
            except Exception as e:
                logger.warning(f"NCX parse error: {e}")

        # Shared content extractor
        def chapter_paras(html: str) -> list:
            soup = BeautifulSoup(html, "lxml")
            userstuff_divs = soup.find_all(
                "div", class_=re.compile(r"^userstuff\d+$", re.I)
            )
            body = (
                userstuff_divs[-1] if userstuff_divs
                else soup.find(id="chapters")
                or soup.find(class_=re.compile(r"userstuff", re.I))
                or soup.find("body")
            )
            if not body:
                return []
            return extract_paragraphs(body)

        # 5. Walk full spine in order to build chapters.
        chapters = []
        spine_ids = [i.get("idref") for i in spine_el.findall(f"{{{OPF}}}itemref")]

        if ncx_chapter_map:
            for sid in spine_ids:
                href = manifest.get(sid, "")
                if not href:
                    continue
                if href in ncx_chapter_map:
                    html = _read_xhtml(zf, opf_dir, href)
                    if not html:
                        logger.warning(f"EPUB: could not read chapter {href}")
                        continue
                    paras = chapter_paras(html)
                    chapters.append({"title": ncx_chapter_map[href], "paragraphs": paras})
                elif href in ncx_all_hrefs:
                    continue
                else:
                    html = _read_xhtml(zf, opf_dir, href)
                    if not html:
                        continue
                    soup_cont = BeautifulSoup(html, "lxml")
                    ud = soup_cont.find_all(
                        "div", class_=re.compile(r"^userstuff\d+$", re.I)
                    )
                    if not ud:
                        continue
                    story_div = ud[-1]
                    paras = extract_paragraphs(story_div)
                    if not paras:
                        continue
                    heading = story_div.find(["h1", "h2", "h3"])
                    if heading and chapters:
                        ch_title = heading.get_text(" ", strip=True)
                        chapters.append({"title": ch_title, "paragraphs": paras})
                        logger.info(f"EPUB: new chapter {ch_title!r} from {href}")
                    elif chapters:
                        chapters[-1]["paragraphs"].extend(paras)
                        logger.info(f"EPUB: appended {len(paras)} paras to last chapter from {href}")
        else:
            SPINE_SKIP = {"cover", "toc", "nav", "colophon", "title-page", "titlepage"}
            for sid in spine_ids:
                href = manifest.get(sid, "")
                if not href:
                    continue
                base = href.split("/")[-1].split(".")[0].lower()
                if any(s in base for s in SPINE_SKIP):
                    continue
                html = _read_xhtml(zf, opf_dir, href)
                if not html:
                    continue
                paras = chapter_paras(html)
                if not paras:
                    continue
                soup2 = BeautifulSoup(html, "lxml")
                h = soup2.find(["h2", "h3"])
                ch_title = h.get_text(strip=True) if h else f"Chapter {len(chapters) + 1}"
                chapters.append({"title": ch_title, "paragraphs": paras})

        if not chapters:
            raise ValueError("No readable content found. Make sure this is an AO3 EPUB file.")

        return {"title": title, "author": author, "chapters": chapters, "meta": meta}


@app.route("/upload-epub", methods=["POST"])
def upload_epub():
    if "file" not in request.files:
        return jsonify({"error": "No file received."}), 400
    f = request.files["file"]
    if not f.filename.lower().endswith(".epub"):
        return jsonify({"error": "Please upload a .epub file."}), 400
    epub_bytes = f.read(MAX_EPUB_BYTES + 1)
    if len(epub_bytes) > MAX_EPUB_BYTES:
        return jsonify({"error": "File too large (max 50 MB)."}), 413
    try:
        data = parse_epub(epub_bytes)
        return jsonify(data)
    except zipfile.BadZipFile:
        return jsonify({"error": "File doesn't look like a valid EPUB (bad zip)."}), 422
    except ValueError as e:
        # ValueErrors from parse_epub already carry a user-friendly message.
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        logger.exception("EPUB parse error")
        return jsonify({"error": f"Could not parse EPUB: {e}"}), 422


@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/healthz")
def healthz():
    return ("ok", 200, {"Content-Type": "text/plain; charset=utf-8"})


@app.errorhandler(413)
def too_large(_e):
    return jsonify({"error": "Request body too large."}), 413


MAX_RAW_TEXT_BYTES = 5 * 1024 * 1024  # 5 MB pasted text cap


@app.route("/fetch-fic", methods=["POST"])
def fetch_fic():
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    raw_text = (data.get("raw_text") or "").strip()

    if raw_text:
        if len(raw_text.encode("utf-8", errors="ignore")) > MAX_RAW_TEXT_BYTES:
            return jsonify({"error": "Pasted text too large (max 5 MB)."}), 413
        paras = [l.strip() for l in raw_text.split("\n") if l.strip()]
        if not paras:
            return jsonify({"error": "Pasted text is empty."}), 400
        return jsonify({
            "title": "Pasted Text",
            "author": "Unknown",
            "chapters": [{"title": "Full Text", "paragraphs": paras}],
        })

    if not url:
        return jsonify({"error": "Provide a URL or raw text"}), 400

    if "archiveofourown.org" not in url:
        return jsonify({"error": "Only AO3 URLs are supported"}), 400

    try:
        result = run_async(fetch_ao3(url))
        return jsonify(result)
    except IOError as e:
        code = str(e)
        if code == "shields":
            return jsonify({"error": "AO3's shields are up right now — they do this during high traffic. Wait a minute and tap Try Again."}), 503
        if code == "429":
            return jsonify({"error": "AO3 is rate-limiting us (429). Please wait a minute or two and try again — or download the EPUB from AO3 and upload it directly."}), 429
        return jsonify({"error": f"AO3 returned HTTP {code}. The work may be members-only or the URL is wrong."}), 502
    except ValueError as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        logger.exception("fetch-fic error")
        return jsonify({"error": f"Failed to fetch fic: {str(e)}"}), 500


@app.route("/fic-meta", methods=["GET"])
def fic_meta():
    """Lightweight fetch — title + author only, no chapter content."""
    url = request.args.get("url", "").strip()
    if not url or "archiveofourown.org" not in url:
        return jsonify({"error": "Invalid AO3 URL"}), 400

    m = re.search(r"/works/(\d+)", url)
    if not m:
        return jsonify({"error": "Not an AO3 work URL — expected /works/{id} in the link."}), 400
    fetch_url = f"https://archiveofourown.org/works/{m.group(1)}?view_adult=true"

    async def _fetch():
        async with AsyncSession(impersonate=IMPERSONATE) as s:
            resp = await s.get(fetch_url, headers=HEADERS, allow_redirects=True, timeout=HTTP_TIMEOUT_SEC)
            if resp.status_code == 429:
                raise IOError("429")
            if resp.status_code != 200:
                raise IOError(str(resp.status_code))
            if "Shields are up" in resp.text:
                raise IOError("shields")
            soup = BeautifulSoup(resp.text, "html.parser")
            title_tag = soup.select_one("h2.title.heading")
            title = title_tag.get_text(strip=True) if title_tag else "Unknown Title"
            author_tag = soup.select_one("h3.byline.heading a")
            author = author_tag.get_text(strip=True) if author_tag else "Unknown Author"
            ch_opts = soup.select("#selected_id option")
            ch_count = len(ch_opts) if ch_opts else 1
            return {"title": title, "author": author, "chapterCount": ch_count, "meta": extract_meta(soup)}

    try:
        result = run_async(_fetch())
        return jsonify(result)
    except IOError as e:
        code = str(e)
        if code == "shields":
            return jsonify({"error": "AO3's shields are up right now. Wait a minute and try again."}), 503
        if code == "429":
            return jsonify({"error": "AO3 is rate-limiting us. Wait a minute."}), 429
        return jsonify({"error": f"AO3 returned HTTP {code}. Work may be members-only."}), 502
    except Exception as e:
        logger.warning(f"fic-meta error: {e}")
        return jsonify({"error": str(e)}), 502


@app.route("/voices", methods=["GET"])
def list_voices():
    async def _get():
        voices = await edge_tts.list_voices()
        deduped: dict = {}
        for v in voices:
            if not v.get("Locale", "").startswith("en-"):
                continue
            short = v["ShortName"]
            is_multi = "Multilingual" in short
            base = "".join(short.split("-")[2:]).replace("Multilingual", "").replace("Neural", "")
            key = (v["Locale"], base.lower())
            if key not in deduped or is_multi:
                if key in deduped and not is_multi:
                    deduped[key] = v
                elif key not in deduped:
                    deduped[key] = v
        return [
            {
                "name": v["ShortName"],
                "label": v.get("FriendlyName", v["ShortName"]),
                "locale": v["Locale"],
                "gender": v["Gender"],
            }
            for v in deduped.values()
        ]

    try:
        result = run_async(_get())
        return jsonify(result)
    except Exception as e:
        logger.exception("voices error")
        return jsonify({"error": str(e)}), 500


@app.route("/tts", methods=["POST"])
def tts():
    data = request.get_json(force=True, silent=True) or {}
    text = (data.get("text") or "").strip()
    voice = (data.get("voice") or "en-US-AriaNeural").strip()

    if not text:
        return jsonify({"error": "text is required"}), 400
    if len(text) > MAX_TTS_TEXT_LEN:
        return jsonify({"error": f"text too long (max {MAX_TTS_TEXT_LEN} chars)"}), 413

    key = cache_key(text, voice)
    cache_path = AUDIO_CACHE_DIR / f"{key}.mp3"

    def _serve(path: Path):
        # Touch mtime for LRU recency.
        try:
            os.utime(path, None)
        except OSError:
            pass
        return send_file(str(path), mimetype="audio/mpeg", conditional=True)

    if cache_path.exists() and cache_path.stat().st_size > 0:
        return _serve(cache_path)

    # Coalesce concurrent identical requests so workers don't both generate.
    lock = _tts_lock_for(key)
    with lock:
        # Re-check after acquiring lock.
        if cache_path.exists() and cache_path.stat().st_size > 0:
            return _serve(cache_path)

        # Use a unique tmp path per process+thread so concurrent generations
        # across processes (e.g. multiple gunicorn workers) cannot collide.
        tmp_path = cache_path.with_name(
            f"{key}.{os.getpid()}.{threading.get_ident()}.mp3.tmp"
        )

        async def _gen():
            communicate = edge_tts.Communicate(text, voice)
            with open(tmp_path, "wb") as f:
                async for chunk in communicate.stream():
                    if chunk["type"] == "audio":
                        f.write(chunk["data"])

        try:
            run_async(asyncio.wait_for(_gen(), timeout=TTS_TIMEOUT_SEC))
            if not tmp_path.exists() or tmp_path.stat().st_size == 0:
                raise RuntimeError("edge-tts produced empty output")
            # Atomic publish: only complete files become visible at cache_path.
            os.replace(tmp_path, cache_path)
        except asyncio.TimeoutError:
            logger.warning(f"TTS timeout (voice={voice}, len={len(text)})")
            try: tmp_path.unlink(missing_ok=True)
            except OSError: pass
            return jsonify({"error": "TTS service timed out, please retry."}), 504
        except Exception as e:
            logger.exception("TTS generation error")
            try: tmp_path.unlink(missing_ok=True)
            except OSError: pass
            return jsonify({"error": f"TTS failed: {e}"}), 500

    # Best-effort LRU eviction outside the lock.
    _evict_audio_cache(AUDIO_CACHE_MAX_MB * 1024 * 1024)
    return _serve(cache_path)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
