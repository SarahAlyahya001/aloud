# Aloud

A web app that turns long-form fiction into a narrated, audiobook-like reading
experience. Add a story — an EPUB, a URL, or pasted text — and listen with natural
neural voices while the text scrolls and highlights in sync.

<img src="docs/screenshot.png" width="390" alt="Aloud library screen: stories with reading progress, status badges and collections">

## Features

- **Library** — stories are stored in the browser (IndexedDB), organized into
  collections, searchable, with reading position saved per story
- **Narration** — dozens of neural voices via Microsoft Edge TTS, with speed
  control and a sticky mobile player (play/pause, skip, scrub)
- **Synchronized reading** — paragraph-level audio with auto-scroll and
  highlighting; the next chunks are pre-buffered so playback never stalls
- **Three ways in** — upload an EPUB, import from an Archive of Our Own URL, or
  paste raw text
- **Chapter updates** — imported works can be re-checked for new chapters and
  updated in place
- **Backup / restore** — the whole library exports to a single JSON file
- Dark, OLED-friendly UI with theme accents and an optional custom header image

## Running locally

```bash
pip install -r requirements.txt
python app.py
```

Open http://localhost:5000. Python 3.11+.

### Docker

```bash
docker build -t aloud .
docker run -p 5000:10000 aloud
```

A `render.yaml` blueprint is included for one-click deployment on Render.

## Architecture notes

- **Backend** (`app.py`, Flask) has three jobs: parse EPUBs (spine + NCX walking,
  front/back-matter filtering), fetch works from Archive of Our Own, and stream
  text-to-speech audio.
- **Fetching is deliberately polite.** Requests to AO3 use realistic browser
  headers, sequential (never concurrent) chapter fetching with randomized delays,
  exponential backoff on 429 responses, and a cooldown-then-retry pass for
  transiently failed chapters. Partial results are never silently returned — if a
  chapter can't be fetched, the whole import fails loudly.
- **TTS audio is cached on disk** keyed by SHA-256 of voice + text, with LRU
  eviction and atomic file publishing, so concurrent requests for the same
  paragraph generate audio exactly once.
- **The frontend is a single dependency-free file** (`static/index.html`,
  vanilla JS). Story text lives in IndexedDB (localStorage's ~5 MB cap is too
  small for novel-length works); small metadata stays in localStorage so the
  library renders synchronously on load.

## License

[MIT](LICENSE)
