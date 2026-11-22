#!/usr/bin/env python3
"""
OncoPulse natural-voice audio.

Runs after the weekly update (see .github/workflows/generate_audio.yml). For the
top N articles in each disease group (by importance_score), it reads the title,
journal and abstract with the Kokoro text-to-speech model, saves an MP3, and
uploads it to a public Supabase Storage bucket. A manifest.json in the bucket
lists every article that has audio; the dashboard plays those files and uses
the device's own voice for everything else.

Files live in one folder per week (named by data.json's generated_at date).
Folders older than keep_weeks are deleted. Re-running is safe: files already
uploaded for the week are skipped, and the manifest is refreshed as it goes,
so articles become playable one by one.

Settings: pipeline/audio_settings.json
Environment:
  SUPABASE_URL                Project URL, e.g. https://xxxx.supabase.co
  SUPABASE_SERVICE_ROLE_KEY   Service-role key (server-side only)
  KOKORO_MODEL_DIR            Folder with kokoro-v1.0.onnx and voices-v1.0.bin

Local test without uploading:
  python pipeline/generate_audio.py --out-dir /tmp/audio --limit 3
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

import numpy as np
import requests

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = json.loads((ROOT / "pipeline" / "audio_settings.json").read_text())
DATA_JSON = ROOT / "dashboard" / "data.json"
GROUPS_JSON = ROOT / "pipeline" / "disease_groups.json"

# Mid-level ids the dashboard's BROAD_GROUPS also maps (index.html); the
# pipeline doesn't assign them today, but keep grouping identical to the tabs.
EXTRA_IDS = {
    "b_cell_lymphomas": "lymphoma", "t_cell_lymphomas": "lymphoma",
    "acute_leukemias": "leukemia", "chronic_leukemias": "leukemia",
    "plasma_cell": "myeloma",
}

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
BUCKET = SETTINGS.get("bucket", "audio")
MANIFEST = "manifest.json"
SAMPLE_RATE = 24000


# ─── Text ─────────────────────────────────────────────────────────────────────
class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "p"):
            self.parts.append(" ")

    def handle_data(self, data):
        self.parts.append(data)


def plain(s: str) -> str:
    p = _Text()
    p.feed(s or "")
    return re.sub(r"\s+", " ", html.unescape("".join(p.parts))).strip()


def label_case(m: re.Match) -> str:
    # "BACKGROUND:" -> "Background." so it isn't spelled out letter by letter
    return m.group(1).strip().capitalize() + ". "


def speech_text(a: dict) -> str:
    abstract = re.sub(r"\b([A-Z][A-Z ,&/-]{3,40}):\s", label_case, plain(a.get("abstract") or ""))
    title = re.sub(r"^\s*\[[^\]]{1,40}\]\s*", "", plain(a.get("title") or ""))   # drop "[Articles] " labels
    parts = [title.rstrip(".") + ".", f"Published in {plain(a.get('journal') or 'an unknown journal')}."]
    if abstract:
        parts.append(abstract)
    return " ".join(parts)


# ─── Selection ────────────────────────────────────────────────────────────────
def load_group_map() -> dict[str, str]:
    groups = json.loads(GROUPS_JSON.read_text())["groups"]
    leaf = {i: g["id"] for g in groups for i in g["ids"]}
    leaf.update(EXTRA_IDS)
    return leaf


def select(articles: list[dict], top_n: int) -> list[dict]:
    """Top N per disease group, interleaved by rank so the most important
    articles in every group are made first."""
    leaf = load_group_map()
    by_group: dict[str, list[dict]] = {}
    for a in articles:
        by_group.setdefault(leaf.get(a.get("disease"), "other"), []).append(a)
    ranked = [sorted(xs, key=lambda a: -(a.get("importance_score") or 0))[:top_n] for xs in by_group.values()]
    out = []
    for i in range(top_n):
        out += [xs[i] for xs in ranked if i < len(xs)]
    return out


# ─── Supabase Storage ─────────────────────────────────────────────────────────
def sb(method: str, path: str, **kw) -> requests.Response:
    headers = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}", **kw.pop("headers", {})}
    r = requests.request(method, f"{SUPABASE_URL}/storage/v1/{path}", headers=headers, timeout=120, **kw)
    return r


def ensure_bucket():
    r = sb("GET", f"bucket/{BUCKET}")
    if r.ok:
        return
    r = sb("POST", "bucket", json={"id": BUCKET, "name": BUCKET, "public": True,
                                   "allowed_mime_types": ["audio/mpeg", "application/json"],
                                   "file_size_limit": 20 * 1024 * 1024})
    if not r.ok and "already exists" not in r.text:
        sys.exit(f"Could not create bucket '{BUCKET}': {r.status_code} {r.text}")
    print(f"Created public storage bucket '{BUCKET}'")


def list_dir(prefix: str) -> list[dict]:
    items, offset = [], 0
    while True:
        r = sb("POST", f"object/list/{BUCKET}", json={"prefix": prefix, "limit": 1000, "offset": offset,
                                                       "sortBy": {"column": "name", "order": "asc"}})
        r.raise_for_status()
        batch = r.json()
        items += batch
        if len(batch) < 1000:
            return items
        offset += 1000


def week_folders() -> list[str]:
    return [i["name"] for i in list_dir("") if i.get("id") is None and re.fullmatch(r"\d{4}-\d{2}-\d{2}", i["name"])]


def upload(path: str, body: bytes, content_type: str, cache: str):
    r = sb("POST", f"object/{BUCKET}/{path}", data=body,
           headers={"Content-Type": content_type, "x-upsert": "true", "cache-control": cache})
    if not r.ok:
        raise RuntimeError(f"Upload of {path} failed: {r.status_code} {r.text}")


def delete_old(folders: list[str], week: str, keep_weeks: int) -> list[str]:
    cutoff = dt.date.fromisoformat(week) - dt.timedelta(days=7 * keep_weeks - 1)
    old = [f for f in folders if dt.date.fromisoformat(f) < cutoff]
    for f in old:
        paths = [f"{f}/{i['name']}" for i in list_dir(f) if i.get("id")]
        for k in range(0, len(paths), 500):
            sb("DELETE", f"object/{BUCKET}", json={"prefixes": paths[k:k + 500]}).raise_for_status()
        print(f"Deleted {len(paths)} files from {f} (older than {keep_weeks} weeks)")
    return [f for f in folders if f not in old]


def write_manifest(folders: list[str]):
    files = {}
    for f in sorted(folders):                       # newer weeks overwrite older ones
        for i in list_dir(f):
            if i.get("id") and i["name"].endswith(".mp3"):
                files[i["name"][:-4]] = f"{f}/{i['name']}"
    body = json.dumps({"voice": SETTINGS["voice"], "updated_at": dt.datetime.utcnow().isoformat() + "Z",
                       "files": files}, separators=(",", ":")).encode()
    upload(MANIFEST, body, "application/json", "max-age=60")
    return len(files)


# ─── Audio ────────────────────────────────────────────────────────────────────
def to_mp3(samples: np.ndarray) -> bytes:
    import lameenc
    enc = lameenc.Encoder()
    enc.set_bit_rate(48)
    enc.set_in_sample_rate(SAMPLE_RATE)
    enc.set_channels(1)
    enc.set_quality(2)
    pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes()
    return enc.encode(pcm) + enc.flush()


def safe_name(uid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", uid)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", help="write MP3s here instead of uploading (local test)")
    ap.add_argument("--limit", type=int, help="stop after this many new clips")
    ap.add_argument("--dry-run", action="store_true", help="only list the articles that would get audio")
    args = ap.parse_args()

    data = json.loads(DATA_JSON.read_text())
    week = (data.get("generated_at") or dt.date.today().isoformat())[:10]
    chosen = select(data["articles"], int(SETTINGS["top_per_group"]))
    print(f"Week {week}: {len(chosen)} articles selected (top {SETTINGS['top_per_group']} per disease group)")
    if args.dry_run:
        for a in chosen:
            print(f"  {a.get('importance_score', 0):6.1f}  {a.get('disease', ''):22} {a['title'][:80]}")
        return

    local = Path(args.out_dir) if args.out_dir else None
    if local:
        local.mkdir(parents=True, exist_ok=True)
        done = {p.stem for p in local.glob("*.mp3")}
    else:
        if not (SUPABASE_URL and SERVICE_KEY):
            sys.exit("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set (or use --out-dir)")
        ensure_bucket()
        folders = week_folders()
        folders = delete_old(folders, week, int(SETTINGS["keep_weeks"]))
        if week not in folders:
            folders.append(week)
        done = {i["name"][:-4] for i in list_dir(week) if i.get("id") and i["name"].endswith(".mp3")}
        write_manifest(folders)

    from kokoro_onnx import Kokoro
    model_dir = Path(os.environ.get("KOKORO_MODEL_DIR", ROOT / "pipeline" / ".kokoro"))
    kokoro = Kokoro(str(model_dir / "kokoro-v1.0.onnx"), str(model_dir / "voices-v1.0.bin"))

    made, started = 0, time.time()
    for n, a in enumerate(chosen, 1):
        name = safe_name(a["uid"])
        if name in done:
            continue
        if args.limit and made >= args.limit:
            break
        t = time.time()
        text = speech_text(a)
        samples, sr = kokoro.create(text, voice=SETTINGS["voice"], speed=float(SETTINGS.get("speed", 1.0)), lang="en-us")
        assert sr == SAMPLE_RATE, sr
        mp3 = to_mp3(samples)
        if local:
            (local / f"{name}.mp3").write_bytes(mp3)
        else:
            upload(f"{week}/{name}.mp3", mp3, "audio/mpeg", "max-age=31536000")
        made += 1
        print(f"[{n}/{len(chosen)}] {len(samples) / sr:5.0f}s audio in {time.time() - t:4.0f}s  {a['title'][:70]}", flush=True)
        if not local and made % 10 == 0:
            write_manifest(folders)                 # make finished clips playable as we go

    if not local:
        total = write_manifest(folders)
        print(f"Manifest lists {total} files across {len(folders)} week(s)")
    print(f"Made {made} new clips in {(time.time() - started) / 60:.1f} min")


if __name__ == "__main__":
    main()
