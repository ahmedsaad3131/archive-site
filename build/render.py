#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wa_render.py - turn a WhatsApp chat export into one self-contained HTML page.

Input : a .zip produced by WhatsApp "Export chat -> Include media", or an
        unpacked folder holding "_chat.txt" (or "WhatsApp Chat with X.txt")
        plus the media files.
Output: a single .html file with every image/video/voice note inlined as a
        base64 data URI. No network requests at all: it opens offline, on a
        phone or a desktop browser.

Usage:
    python3 wa_render.py "export.zip" -o chat.html \
        --me "Me" --contact "Contact"

Options that matter:
    --me NAME        which sender is "me" (outgoing). Auto-detected when the
                     export has exactly two senders (the one that is not the
                     contact name wins).
    --contact NAME   name shown in the header. Default: from the export name.
    --theme light|dark
    --max-image      long edge in px for inlined photos (default 1280)
    --max-video-mb   embed a video inline up to this size (default 16)
    --no-video       never embed video, only the poster frame
    --date-order     auto|dmy|mdy  (auto = sniffed from the whole file)
    --max-messages   stop after N messages (debug)
"""

import argparse
import base64
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import zipfile
from pathlib import Path

# ---------------------------------------------------------------- constants

LRM, RLM = "\u200e", "\u200f"
NARROW_NBSP = "\u202f"

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif"}
VIDEO_EXT = {".mp4", ".3gp", ".mov", ".mkv", ".webm", ".m4v"}
AUDIO_EXT = {".opus", ".ogg", ".oga", ".m4a", ".mp3", ".aac", ".amr", ".wav"}
DOC_EXT = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt",
           ".csv", ".zip", ".rar", ".vcf", ".apk", ".epub"}

# "…[26/12/2026, 2:06:11 AM] Name: text"  (Android, also with Arabic comma / ص م)
TS_BRACKET = re.compile(
    r"^[\s\u200e\u200f]*[\[\(]\s*"
    r"(\d{1,4}[./\-\u2013]\d{1,2}[./\-\u2013]\d{1,4})"
    r"\s*[,،]?\s*"
    r"(\d{1,2}:\d{2}(?::\d{2})?)\s*"
    r"([AaPp]\.?\s?[Mm]\.?|[صم])?\s*"
    r"[\]\)]\s?"
    r"(.*)$",
    re.S,
)
# "26/12/2026, 2:06 - Name: text"   (older Android, iOS)
TS_DASH = re.compile(
    r"^[\s\u200e\u200f]*"
    r"(\d{1,4}[./\-\u2013]\d{1,2}[./\-\u2013]\d{1,4})"
    r"\s*[,،]?\s*"
    r"(\d{1,2}:\d{2}(?::\d{2})?)\s*"
    r"([AaPp]\.?\s?[Mm]\.?|[صم])?\s+[-\u2013]\s+"
    r"(.*)$",
    re.S,
)

SENDER_RE = re.compile(r"^([^:\n]{1,64}?):\s(.*)$", re.S)

# media markers -------------------------------------------------------------
ATTACHED_RE = re.compile(r"\u200e?<\s*attached:\s*([^>]+?)\s*>", re.I)
OMITTED_RE = re.compile(
    r"\u200e?(image|video|audio|voice message|sticker|GIF|document|contact card|video note)"
    r"\s+omitted", re.I)
IOS_ATTACHED_RE = re.compile(
    r"\u200e?([\w\-. ()]{1,120}\.(?:jpe?g|png|gif|webp|mp4|3gp|mov|opus|ogg|m4a|mp3|aac|pdf|"
    r"docx?|xlsx?|pptx?|txt|csv|zip|vcf|apk|heic))\s*\(\s*file attached\s*\)", re.I)
EDITED_RE = re.compile(r"\u200e?<\s*this message was edited\s*>", re.I)
DELETED_RE = re.compile(r"^\u200e?(you deleted this message|this message was deleted|تم حذف هذه الرسالة|تم حذف هذه الرساله)$", re.I)

SYSTEM_HINTS = [
    "messages and calls are end-to-end encrypted",
    "you changed the group icon", "you changed this group's icon",
    "changed the group icon", "changed this group's icon",
    "changed the subject", "you created group", "created group",
    "added you", "you were added", "joined using this group's invite link",
    "joined using this group", "you joined", "left", "you removed",
    "changed their phone number", "deleted this group",
    "رسائلكم ومكالماتكم مشفرة", "تم تشفير", "أنشأ المجموعة", "انشأ المجموعة",
    "غيّر رمز المجموعة", "غير رمز المجموعة", "انضم باستخدام رابط",
    "تمت إضافتك", "تمت اضافتك", "غيّر الموضوع", "غير الموضوع", "أنشأت المجموعة",
]


def norm(s: str) -> str:
    return (s.replace(NARROW_NBSP, " ").replace("\u00a0", " ")
             .replace("\u200e", "").replace("\u200f", "").strip())


def parse_date(s: str, order: str) -> dt.date:
    parts = re.split(r"[./\-\u2013]", s)
    a, b, c = (int(p) for p in parts)
    if order == "mdy":
        m, d, y = a, b, c
    else:
        d, m, y = a, b, c
    if y < 100:
        y += 2000 if y < 70 else 1900
    return dt.date(y, m, d)


def parse_time(s: str, ampm: str) -> dt.time:
    bits = [int(x) for x in s.split(":")]
    while len(bits) < 3:
        bits.append(0)
    h, mi, se = bits[:3]
    ap = (ampm or "").lower().replace(".", "").replace(" ", "")
    if ap in ("pm", "م") and h < 12:
        h += 12
    elif ap in ("am", "ص") and h == 12:
        h = 0
    if h > 23:
        h = 0
    return dt.time(h, mi, min(se, 59))


def sniff_date_order(lines) -> str:
    """Android writes dates in the phone locale. Decide dd/mm vs mm/dd from data."""
    first, second = [], []
    for ln in lines[:20000]:
        m = TS_BRACKET.match(ln) or TS_DASH.match(ln)
        if not m:
            continue
        p = re.split(r"[./\-\u2013]", m.group(1))
        if len(p) == 3:
            try:
                first.append(int(p[0])); second.append(int(p[1]))
            except ValueError:
                pass
    if any(v > 12 for v in second) and not any(v > 12 for v in first):
        return "mdy"
    if any(v > 12 for v in first) and not any(v > 12 for v in second):
        return "dmy"
    return "dmy"


def media_kind(name: str, hint: str = "") -> str:
    ext = Path(name).suffix.lower()
    h = hint.lower()
    if ext == ".webp" and ("sticker" in h or name.upper().startswith("STK")):
        return "sticker"
    if ext in IMAGE_EXT:
        return "sticker" if "sticker" in h else "image"
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "voice" if ("audio" in h or "ptt" in name.lower() or "voice" in h) else "audio"
    if ext in DOC_EXT:
        return "document"
    return "document"


def parse_export(text: str, date_order: str = "auto"):
    """Return (messages, senders). Multi-line messages are folded into the parent."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("\ufeff"):
        text = text[1:]
    raw_lines = text.split("\n")
    if date_order == "auto":
        date_order = sniff_date_order(raw_lines)

    msgs, senders = [], {}
    for ln in raw_lines:
        m = TS_BRACKET.match(ln) or TS_DASH.match(ln)
        if not m:
            if msgs and ln.strip() != "":
                # continuation of a multi-line message
                msgs[-1]["raw"] += "\n" + ln
            elif msgs and ln.strip() == "":
                msgs[-1]["raw"] += "\n"
            continue
        date_s, time_s, ampm, body = m.group(1), m.group(2), m.group(3), m.group(4)
        try:
            d = parse_date(date_s, date_order)
            t = parse_time(time_s, ampm)
        except ValueError:
            continue
        body = body.replace("\u200e", "\u200e")  # keep LRM: it marks system/media lines
        sm = SENDER_RE.match(body)
        sender = None
        if sm:
            cand = norm(sm.group(1))
            rest = sm.group(2)
            looks_system = any(h in body.lower() for h in SYSTEM_HINTS) and len(cand) > 40
            if cand and not looks_system:
                sender = cand
                body = rest
        if sender:
            senders[sender] = senders.get(sender, 0) + 1
        msgs.append({"ts": dt.datetime.combine(d, t), "sender": sender,
                     "raw": body, "date_order": date_order})
    for m in msgs:
        classify(m)
    return msgs, senders, date_order


def classify(m):
    """Split raw text into text / caption / media descriptor / system."""
    raw = m["raw"].strip("\n")
    body = raw.replace("\u200e", "").strip()
    m["system"] = m["sender"] is None
    m["text"] = body
    m["caption"] = ""
    m["media"] = None
    m["edited"] = bool(EDITED_RE.search(raw))
    m["deleted"] = bool(DELETED_RE.match(body))
    if m["system"]:
        m["text"] = body
        return

    name = None
    kind = None
    am = ATTACHED_RE.search(raw)
    if am:
        name = am.group(1).strip()
        kind = media_kind(name)
        body = ATTACHED_RE.sub("", raw).replace("\u200e", "").strip()
    else:
        im = IOS_ATTACHED_RE.search(raw)
        if im:
            name = im.group(1).strip()
            kind = media_kind(name)
            body = IOS_ATTACHED_RE.sub("", raw).replace("\u200e", "").strip()
        else:
            om = OMITTED_RE.search(raw)
            if om:
                word = om.group(1).lower()
                kind = {"image": "image", "video": "video", "audio": "voice",
                        "voice message": "voice", "sticker": "sticker",
                        "gif": "video", "document": "document",
                        "contact card": "document", "video note": "video"}.get(word, "document")
                name = None
                body = OMITTED_RE.sub("", raw).replace("\u200e", "").strip()
    if kind:
        m["media"] = {"kind": kind, "name": name, "omitted": name is None,
                      "bytes": None, "dur": None, "poster": None, "data": None,
                      "ext": (Path(name).suffix.lower() if name else "")}
    body = EDITED_RE.sub("", body).strip()
    m["text"] = body
    if m["media"]:
        m["caption"] = body
        m["text"] = ""


# ------------------------------------------------------------ media store

class MediaStore:
    """All media from the export, addressable by file name."""

    def __init__(self, entries: dict):
        self.entries = entries                 # full_name -> ("zip", zf, name) | ("dir", Path)
        self.by_base = {}
        for full, ref in entries.items():
            base = Path(full.replace("\\", "/")).name.lower()
            self.by_base.setdefault(base, []).append(full)
        self.used = set()

    @staticmethod
    def from_zip(zip_path: Path):
        zf = zipfile.ZipFile(zip_path)
        entries = {}
        for info in zf.infolist():
            if info.is_dir():
                continue
            n = info.filename
            if "__MACOSX" in n or n.endswith(".DS_Store"):
                continue
            entries[n] = ("zip", zf, n)
        return MediaStore(entries), zf

    @staticmethod
    def from_dir(root: Path):
        entries = {}
        for p in root.rglob("*"):
            if p.is_file() and p.name != ".DS_Store":
                entries[str(p.relative_to(root))] = ("dir", p)
        return MediaStore(entries), None

    def read(self, full: str) -> bytes:
        ref = self.entries[full]
        if ref[0] == "zip":
            return ref[1].read(ref[2])
        return Path(ref[1]).read_bytes()

    def find(self, name: str, kind: str, ts=None):
        """Resolve an export filename to a stored file. Returns full name or None."""
        if not name:
            return None
        base = Path(name.replace("\\", "/")).name.lower()
        cands = self.by_base.get(base, [])
        if cands:
            return cands[0]          # the same file can legitimately be sent twice
        # 1. the same photo/video token (e.g. PHOTO-2026-12-26-02-06-11) in another name
        tok = re.search(r"(PHOTO|VIDEO|AUDIO|PTT|STICKER|DOC|IMG|VID)[-_].*", name, re.I)
        if tok:
            stem = Path(name).stem.lower()
            for b, fulls in self.by_base.items():
                if stem in b or b.startswith(stem[:18]):
                    for c in fulls:
                        if c not in self.used:
                            return c
        # 2. same kind, unused, oldest first (exports often rename files)
        exts = {"image": IMAGE_EXT, "sticker": {".webp"}, "video": VIDEO_EXT,
                "voice": AUDIO_EXT, "audio": AUDIO_EXT, "document": DOC_EXT}[kind]
        pool = [(Path(f).name, f) for f in self.entries
                if Path(f).suffix.lower() in exts and f not in self.used]
        pool.sort()
        return pool[0][1] if pool else None


def shrink_video(data: bytes, ext: str, limit: int):
    """Re-encode a video to fit under `limit` bytes (720p, then 640p, then 480p)."""
    import shutil as _sh
    d = tempfile.mkdtemp(prefix="wavid_")
    src = os.path.join(d, "in" + (ext or ".mp4"))
    with open(src, "wb") as fh:
        fh.write(data)
    best = None
    for crf, scale in ((27, "scale=-2:720"), (31, "scale=-2:640"), (34, "scale=-2:480")):
        out = os.path.join(d, f"out_{crf}.mp4")
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vf", scale,
               "-c:v", "libx264", "-crf", str(crf), "-preset", "veryfast",
               "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", out]
        try:
            subprocess.run(cmd, capture_output=True, timeout=300)
        except Exception:
            continue
        if os.path.exists(out):
            sz = os.path.getsize(out)
            if best is None or sz < best[0]:
                best = (sz, out)
            if sz <= limit:
                break
    res = data
    if best:
        with open(best[1], "rb") as fh:
            res = fh.read()
    _sh.rmtree(d, ignore_errors=True)
    return res


def _tmpfile(data: bytes, suffix: str) -> str:
    fd, p = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return p


def image_bytes(data: bytes, max_edge: int, quality: int = 84, force_png=False):
    """Downscale + re-encode -> (bytes, mime, w, h). Falls back to the raw bytes."""
    from PIL import Image, ImageOps
    try:
        im = Image.open(io.BytesIO(data))
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        scale = min(1.0, max_edge / max(w, h))
        if scale < 1.0:
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
            w, h = im.size
        buf = io.BytesIO()
        if force_png:
            im = im.convert("RGBA")
            im.save(buf, "PNG", optimize=True)
            mime = "image/png"
        else:
            im.convert("RGB").save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
            mime = "image/jpeg"
        out = buf.getvalue()
        if len(out) > len(data) and not force_png:
            return data, _sniff_mime(data), w, h
        return out, mime, w, h
    except Exception:
        return data, _sniff_mime(data), 0, 0


def image_data_uri(data: bytes, max_edge: int, quality: int = 84, force_png=False):
    """Downscale + re-encode, return (data_uri, w, h)."""
    out, mime, w, h = image_bytes(data, max_edge, quality, force_png)
    return f"data:{mime};base64," + base64.b64encode(out).decode(), w, h


def _sniff_mime(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data[4:8] == b"ftyp":
        return "video/mp4"
    if data[:4] == b"%PDF":
        return "application/pdf"
    return "application/octet-stream"


def ffprobe_duration(path: str):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out) if out else None
    except Exception:
        return None


def video_poster_bytes(data: bytes, ext: str, max_edge: int = 720):
    """Grab a frame ~1s in (or 10% for very short clips) -> (jpeg_bytes|None, w, h, dur)."""
    src = _tmpfile(data, ext or ".mp4")
    try:
        dur = ffprobe_duration(src)
        at = 0.1 * dur if dur and dur < 2 else 1.0
        fd, out = tempfile.mkstemp(suffix=".jpg"); os.close(fd)
        subprocess.run(["ffmpeg", "-v", "quiet", "-y", "-ss", f"{at:.2f}", "-i", src,
                        "-frames:v", "1", "-vf", f"scale={max_edge}:-2", "-q:v", "4", out],
                       capture_output=True, timeout=60)
        if os.path.getsize(out) == 0:
            subprocess.run(["ffmpeg", "-v", "quiet", "-y", "-i", src, "-frames:v", "1",
                            "-vf", f"scale={max_edge}:-2", "-q:v", "4", out],
                           capture_output=True, timeout=60)
        with open(out, "rb") as fh:
            frame = fh.read()
        os.unlink(out)
        jpg, mime, w, h = image_bytes(frame, max_edge, 78)
        return jpg, w, h, dur
    except Exception:
        return None, 0, 0, None
    finally:
        try:
            os.unlink(src)
        except OSError:
            pass


def video_poster(data: bytes, ext: str):
    """-> (data_uri, w, h, dur)."""
    jpg, w, h, dur = video_poster_bytes(data, ext)
    if not jpg:
        return None, 0, 0, dur
    return "data:image/jpeg;base64," + base64.b64encode(jpg).decode(), w, h, dur


def fake_wave(seed: str, bars: int = 42):
    """Deterministic pseudo-waveform, like WhatsApp's per-note shape."""
    h = hashlib.sha256(seed.encode("utf-8", "ignore")).digest()
    out, val = [], 0.45
    for i in range(bars):
        b = h[i % len(h)] / 255.0
        val = 0.55 * val + 0.45 * (0.18 + 0.82 * b)
        env = 1.0 - 0.35 * abs((i / (bars - 1)) - 0.5) * 2      # fade at the ends
        out.append(max(0.12, min(1.0, val * env)))
    return [round(v, 3) for v in out]


def lazy_uri(opt, md):
    """Build one media data URI on demand (keeps memory flat on huge single-file builds)."""
    full = md.get("lazy_full")
    if not full or not getattr(opt, "store", None):
        return None
    try:
        data = opt.store.read(full)
    except Exception:
        return None
    kind = md["kind"]
    if kind in ("image", "sticker"):
        out, mime, w, h = image_bytes(data, opt.max_image, opt.image_quality,
                                      force_png=(kind == "sticker"))
        return "data:" + mime + ";base64," + base64.b64encode(out).decode()
    if kind == "video":
        if (not opt.no_video) and len(data) <= opt.max_video_mb * 1024 * 1024:
            return "data:" + _sniff_mime(data) + ";base64," + base64.b64encode(data).decode()
        return None
    if kind in ("voice", "audio"):
        if len(data) <= opt.max_audio_mb * 1024 * 1024:
            return "data:" + _sniff_mime(data) + ";base64," + base64.b64encode(data).decode()
        return None
    if kind == "document" and opt.embed_docs and len(data) <= opt.max_doc_mb * 1024 * 1024:
        return "data:" + _sniff_mime(data) + ";base64," + base64.b64encode(data).decode()
    return None


def _ascii_name(name: str, fallback: str = "file") -> str:
    base = Path((name or "").replace("\\", "/")).name
    keep = "".join(c for c in base if c.isascii() and (c.isalnum() or c in "._-"))
    keep = keep.strip("._-") or fallback
    return keep[:80]


def image_size(data: bytes):
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:
        return 0, 0


class Bundle:
    """Writes media next to index.html so the chat can be a plain folder (or a zip of it)."""

    def __init__(self, root, originals: bool = True):
        self.root = Path(root)
        self.media = self.root / "media"
        self.orig = (self.root / "originals") if originals else None
        self.media.mkdir(parents=True, exist_ok=True)
        if self.orig:
            self.orig.mkdir(parents=True, exist_ok=True)
        self.by_key = {}
        self.taken = {}
        self.stats = {"files": 0, "media_bytes": 0, "orig_files": 0, "orig_bytes": 0}

    def _name(self, key, name, ext=None, sub="media"):
        if key in self.by_key:
            return self.by_key[key]
        base = _ascii_name(name, "file")
        if ext and not base.lower().endswith(ext.lower()):
            base = Path(base).stem + ext
        taken = self.taken.setdefault(sub, set())
        stem, suf = Path(base).stem, Path(base).suffix
        n, cand = 1, base
        while cand.lower() in taken:
            n += 1
            cand = f"{stem}-{n}{suf}"
        taken.add(cand.lower())
        self.by_key[key] = cand
        return cand

    def put(self, key, name, data: bytes, ext=None) -> str:
        fn = self._name(key, name, ext)
        (self.media / fn).write_bytes(data)
        self.stats["files"] += 1
        self.stats["media_bytes"] += len(data)
        return "media/" + fn

    def put_original(self, name, data: bytes):
        if not self.orig:
            return
        fn = self._name("orig:" + str(name), name, sub="originals")
        (self.orig / fn).write_bytes(data)
        self.stats["orig_files"] += 1
        self.stats["orig_bytes"] += len(data)


def attach_media(msgs, store: MediaStore, opt, bundle=None):
    """Fill in bytes / data URIs (or media/ paths in bundle mode) / dims / durations."""
    stats = {"found": 0, "missing": 0, "embedded_video": 0, "poster_only": 0, "bytes": 0}
    lazy = (bundle is None) and getattr(opt, "lazy", False)
    for m in msgs:
        md = m.get("media")
        if not md:
            continue
        full = store.find(md["name"], md["kind"], m["ts"])
        if not full:
            md["missing"] = True
            stats["missing"] += 1
            continue
        store.used.add(full)
        md["missing"] = False
        stats["found"] += 1
        try:
            data = store.read(full)
        except Exception:
            md["missing"] = True
            stats["missing"] += 1
            continue
        md["bytes"] = len(data)
        md["stored_as"] = Path(full).name
        kind = md["kind"]
        if kind in ("image", "sticker"):
            if bundle:
                if kind == "sticker" and len(data) <= 512 * 1024:
                    md["data"] = bundle.put(full, md["stored_as"], data)
                    md["w"], md["h"] = image_size(data)
                else:
                    out, mime, w, h = image_bytes(data, opt.max_image, opt.image_quality,
                                                  force_png=(kind == "sticker"))
                    md["data"] = bundle.put(full, md["stored_as"], out,
                                            ".png" if mime == "image/png" else ".jpg")
                    md["w"], md["h"] = w, h
                    if kind == "image":
                        bundle.put_original(md["stored_as"], data)
                stats["bytes"] += len(data)
            elif lazy:
                out, mime, w, h = image_bytes(data, opt.max_image, opt.image_quality,
                                              force_png=(kind == "sticker"))
                md["lazy_full"] = full
                md["w"], md["h"] = w, h
                stats["bytes"] += len(out)
            else:
                uri, w, h = image_data_uri(data, opt.max_image,
                                           force_png=(kind == "sticker"))
                md["data"], md["w"], md["h"] = uri, w, h
                stats["bytes"] += len(uri)
        elif kind == "video" and bundle:
            jpg, w, h, dur = video_poster_bytes(data, md["ext"])
            md["w"], md["h"], md["dur"] = w, h, dur
            if jpg:
                md["poster"] = bundle.put(full + ":p", md["stored_as"], jpg, ".jpg")
            vbytes = data
            fit = getattr(opt, "video_fit_mb", 0) or 0
            if (not opt.no_video) and fit > 0 and len(data) > fit * 1024 * 1024:
                vbytes = shrink_video(data, md["ext"], int(fit * 1024 * 1024))
                md["shrunk"] = True
            if (not opt.no_video) and len(vbytes) <= opt.max_video_mb * 1024 * 1024:
                md["data"] = bundle.put(full, md["stored_as"], vbytes)
                stats["embedded_video"] += 1
            else:
                stats["poster_only"] += 1
            stats["bytes"] += len(data)
        elif kind == "video":
            uri, w, h, dur = video_poster(data, md["ext"])
            md["poster"], md["w"], md["h"] = uri, w, h
            md["dur"] = dur
            if lazy:
                md["lazy_full"] = full
                stats["bytes"] += len(data)
                stats["poster_only"] += 1
                continue
            if uri:
                stats["bytes"] += len(uri)
            if (not opt.no_video) and len(data) <= opt.max_video_mb * 1024 * 1024:
                md["data"] = "data:" + _sniff_mime(data) + ";base64," + base64.b64encode(data).decode()
                md["mime"] = _sniff_mime(data)
                stats["bytes"] += len(md["data"])
                stats["embedded_video"] += 1
            else:
                stats["poster_only"] += 1
        elif kind in ("voice", "audio"):
            p = _tmpfile(data, md["ext"] or ".ogg")
            md["dur"] = ffprobe_duration(p)
            try:
                os.unlink(p)
            except OSError:
                pass
            if md["dur"] is None:
                mm = re.search(r"\((\d{1,2}):(\d{2})\)", m["raw"])
                if mm:
                    md["dur"] = int(mm.group(1)) * 60 + int(mm.group(2))
            md["wave"] = fake_wave(md["name"] or str(m["ts"]))
            if bundle:
                md["data"] = bundle.put(full, md["stored_as"], data)
                stats["bytes"] += len(data)
            elif lazy:
                md["lazy_full"] = full
                stats["bytes"] += len(data)
            elif len(data) <= opt.max_audio_mb * 1024 * 1024:
                md["data"] = "data:" + _sniff_mime(data) + ";base64," + base64.b64encode(data).decode()
                stats["bytes"] += len(md["data"])
        else:  # document
            md["size"] = len(data)
            if bundle:
                md["data"] = bundle.put(full, md["stored_as"], data)
                stats["bytes"] += len(data)
            elif lazy:
                md["lazy_full"] = full
            elif opt.embed_docs and len(data) <= opt.max_doc_mb * 1024 * 1024:
                md["data"] = "data:" + _sniff_mime(data) + ";base64," + base64.b64encode(data).decode()
                stats["bytes"] += len(md["data"])
    return stats


# ------------------------------------------------------------------- styles

def doodle_svg(color: str) -> str:
    """WhatsApp's doodle wallpaper, redrawn as a tileable SVG (no network)."""
    shapes = [
        'M18 40c-6-8-16-4-16 4 0 8 10 13 16 18 6-5 16-10 16-18 0-8-10-12-16-4z',
        'M96 22l5 11 12 1-9 8 2 12-10-6-10 6 2-12-9-8 12-1z',
        'M160 40h34v24h-12l-8 8v-8h-14z',
        'M236 26c-8 0-14 6-14 14s6 14 14 14 14-6 14-14-6-14-14-14zm0 6a8 8 0 110 16 8 8 0 010-16z',
        'M30 120c0-9 7-16 16-16s16 7 16 16v6h-9v-6a7 7 0 10-14 0v6h-9z',
        'M108 104l10 6v22l-10 6-10-6v-22z',
        'M176 108h30v22h-30zM176 108l15 11 15-11',
        'M252 112a12 12 0 100 24 12 12 0 000-24zm0 5a7 7 0 110 14 7 7 0 010-14zM252 106v4M252 138v4',
        'M24 208a14 14 0 100 28 14 14 0 000-28zm-4 7v14l11 6 4-7-9-5z',
        'M104 210l4 9 10 1-7 7 2 10-9-5-9 5 2-10-7-7 10-1z',
        'M168 214h34v20h-34zM168 214l17 12 17-12',
        'M240 212c6 0 10 4 10 10v10h-20v-10c0-6 4-10 10-10zM234 232v6M246 232v6',
    ]
    body = "".join(
        f'<path d="{d}" fill="none" stroke="{color}" stroke-width="1.6" '
        f'stroke-linejoin="round" stroke-linecap="round"/>' for d in shapes)
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="300" height="260" '
           f'viewBox="0 0 300 260">{body}</svg>')
    from urllib.parse import quote
    return "data:image/svg+xml," + quote(svg, safe="")


CSS = r"""
*,*::before,*::after{box-sizing:border-box}
:root{
  --bg:#EFEAE2;--hdr:#008069;--hdr2:#008069;--in:#FFFFFF;--out:#DCF8C6;
  --txt:#111B21;--meta:#667781;--tick:#8696A0;--tickread:#53BDEB;
  --chip:#FFFFFF;--chiptxt:#54656F;--sys:#FFEECD;--systxt:#54656F;
  --bar:#F0F2F5;--input:#FFFFFF;--link:#027EB5;--shadow:0 1px .5px rgba(11,20,26,.13);
  --doodle:__DOODLE_LIGHT__;--wabg:rgba(255,255,255,.72);
}
html[data-theme="dark"]{
  --bg:#0B141A;--hdr:#202C33;--in:#202C33;--out:#005C4B;
  --txt:#E9EDEF;--meta:#8696A0;--tick:#8696A0;--tickread:#53BDEB;
  --chip:#182229;--chiptxt:#8696A0;--sys:#182229;--systxt:#8696A0;
  --bar:#111B15;--input:#2A3942;--link:#53BDEB;--shadow:0 1px .5px rgba(11,20,26,.4);
  --doodle:__DOODLE_DARK__;--wabg:rgba(11,20,26,.75);
}
html.wall #chat{background-size:cover;background-repeat:no-repeat;background-position:center center}
html,body{margin:0;padding:0;height:100%;overflow-x:hidden}
body{
  background:#0d1418;color:var(--txt);direction:rtl;
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",
    "Noto Sans Arabic","Noto Naskh Arabic",Tahoma,"Twemoji Mozilla","Apple Color Emoji",
    "Segoe UI Emoji","Noto Color Emoji",sans-serif;
  font-size:14.2px;line-height:19px;-webkit-text-size-adjust:100%;
  overscroll-behavior-y:none;
}
/* ---- phone column ---- */
#phone{
  position:relative;display:flex;flex-direction:column;height:100vh;height:100dvh;
  width:100%;max-width:480px;margin:0 auto;overflow:hidden;
  background:var(--bg);box-shadow:0 0 40px rgba(0,0,0,.45);
}
@media (min-width:600px){#phone{border-radius:0}}
/* ---- header ---- */
#hdr{
  flex:0 0 auto;display:flex;align-items:center;gap:4px;padding:0 6px 0 2px;
  height:58px;background:var(--hdr);color:#fff;z-index:20;
  box-shadow:0 1px 3px rgba(11,20,26,.2);
}
#hdr .ico{width:32px;height:32px;flex:0 0 auto;display:grid;place-items:center;
  border-radius:50%;color:#fff;background:none;border:0;cursor:pointer;padding:0}
#hdr .ico:active{background:rgba(255,255,255,.12)}
#hdr .ico svg{width:22px;height:22px;fill:currentColor}
#avatar{width:38px;height:38px;border-radius:50%;flex:0 0 auto;display:grid;place-items:center;
  background:#DFE5E7;color:#54656F;font-weight:600;font-size:16px;overflow:hidden;
  background-size:cover;background-position:center}
#who{flex:1 1 auto;min-width:0;margin-inline-start:6px}
#who b{display:block;font-size:13.5px;font-weight:600;line-height:19px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#who span{display:block;font-size:12.5px;line-height:16px;opacity:.9}
/* ---- search ---- */
#searchbar{flex:0 0 auto;display:none;align-items:center;gap:8px;padding:7px 10px;
  background:var(--hdr);z-index:19}
#searchbar.on{display:flex}
#searchbar input{flex:1;border:0;border-radius:18px;padding:7px 14px;font:inherit;
  font-size:13.5px;background:#fff;color:#111B21;outline:none;direction:rtl}
#searchbar .cnt{color:#fff;font-size:12px;opacity:.9;min-width:58px;white-space:nowrap;text-align:center}
#searchbar .x{color:#fff;background:none;border:0;font-size:20px;line-height:1;cursor:pointer}
/* ---- chat ---- */
#chat{
  flex:1 1 auto;overflow-y:auto;overflow-x:hidden;-webkit-overflow-scrolling:touch;
  background-color:var(--bg);background-image:var(--doodle);
  background-repeat:repeat;background-size:300px 260px;background-attachment:scroll;
  padding:8px 0 6px;scroll-behavior:auto;
}
#chat::-webkit-scrollbar{width:6px}
#chat::-webkit-scrollbar-thumb{background:rgba(11,20,26,.2);border-radius:3px}
.daysec{content-visibility:auto;contain-intrinsic-size:auto 3000px}
.row{
  display:flex;padding:1px 8px;content-visibility:auto;
  contain-intrinsic-size:auto 44px;
}
.row.gap{margin-top:9px}
.row.in{justify-content:flex-start}
.row.out{justify-content:flex-end}
.bubble{
  position:relative;max-width:78%;min-width:62px;padding:5px 8px 6px;
  border-radius:8px;box-shadow:var(--shadow);font-size:14.2px;line-height:19px;
  color:var(--txt);word-wrap:break-word;overflow-wrap:anywhere;white-space:pre-wrap;
}
.row.in .bubble{background:var(--in);border-top-right-radius:8px}
.row.out .bubble{background:var(--out)}
.row.in .bubble.tail{border-bottom-right-radius:0}
.row.out .bubble.tail{border-bottom-left-radius:0}
.bubble.tail::after{content:"";position:absolute;bottom:0;width:10px;height:15px;
  background:currentColor;clip-path:path("M10 0C9 5 5 10 0 15h10z")}
.row.in .bubble.tail::after{right:-9px;color:var(--in);transform:scaleX(-1)}
.row.out .bubble.tail::after{left:-9px;color:var(--out)}
.sender{font-size:12.8px;font-weight:600;margin-bottom:1px}
.meta{
  display:inline-flex;align-items:center;gap:3px;vertical-align:bottom;
  margin-inline-start:9px;margin-bottom:-2px;
  padding:0 1px;font-size:11px;line-height:15px;color:var(--meta);border-radius:3px;
  white-space:nowrap;user-select:none;direction:ltr;
}
.meta.block{display:flex;justify-content:flex-start;margin:3px 0 0 0;padding:0}
.row.in .meta{color:var(--meta)}
.meta .tk{display:inline-flex;color:var(--tick)}
.meta.read .tk{color:var(--tickread)}
.meta .tk svg{width:17px;height:11px;display:block}


/* media inside a bubble */
.media{margin:-2px -5px 2px;border-radius:6px;overflow:hidden;line-height:0;position:relative}
.media img{display:block;width:auto;height:auto;max-width:100%;max-height:420px;cursor:zoom-in;
  background:#d9d9d9;border-radius:6px;margin:0 auto}
.media.video img{cursor:pointer}
.playov{position:absolute;inset:0;display:grid;place-items:center;pointer-events:none}
.playov i{width:50px;height:50px;border-radius:50%;background:rgba(11,20,26,.55);
  display:grid;place-items:center;backdrop-filter:blur(2px)}
.playov svg{width:22px;height:22px;fill:#fff;margin-inline-start:2px}
.cap{display:inline;padding:0 1px}
/* sticker */
.sticker .bubble{background:none!important;box-shadow:none;padding:0;max-width:45%}
.sticker .bubble .tail{display:none}
.sticker .sticker-media{margin:0;border-radius:0;background:none}
.sticker img{width:auto;max-width:132px;max-height:132px;height:auto;display:block;background:none!important;
  border-radius:0;filter:drop-shadow(0 1px 2px rgba(0,0,0,.18))}
.sticker .meta{position:absolute;bottom:2px;left:2px;background:rgba(11,20,26,.35);
  border-radius:8px;padding:1px 6px;display:inline-flex;color:#fff;backdrop-filter:blur(3px)}
.sticker .bubble .txt::after{width:52px}
/* voice note */
.vn{display:flex;align-items:center;gap:8px;min-width:190px;max-width:290px;padding:2px 0}
.vn .mic{width:34px;height:34px;flex:0 0 auto;border-radius:50%;background:#6b7c85;
  display:grid;place-items:center}
.vn .mic svg{width:19px;height:19px;fill:#fff}
.vn .play{width:32px;height:32px;flex:0 0 auto;border-radius:50%;border:0;cursor:pointer;
  background:#00A884;color:#fff;display:grid;place-items:center;padding:0}
.vn .play svg{width:15px;height:15px;fill:#fff}
.vn .wave{flex:1 1 auto;display:flex;align-items:center;gap:1.5px;height:26px;cursor:pointer}
.vn .wave i{display:block;width:2.5px;border-radius:2px;background:var(--meta);opacity:.55}
.vn .wave i.on{background:#00A884;opacity:1}
.vn .dur{font-size:11.5px;color:var(--meta);min-width:26px;text-align:center;direction:ltr}
/* document */
.doc{display:flex;align-items:center;gap:10px;min-width:200px;max-width:300px;padding:3px 0}
.doc .dic{width:36px;height:42px;flex:0 0 auto;border-radius:4px;background:#7f66ff;
  display:grid;place-items:center;color:#fff;font-size:9px;font-weight:700;letter-spacing:.3px}
.doc .dic.pdf{background:#E44A4A}.doc .dic.zip{background:#8a8a8a}
.doc .dic.xls,.doc .dic.xlsx{background:#1D6F42}
.doc .dic.doc,.doc .dic.docx{background:#2B579A}
.doc .dinfo{min-width:0;flex:1}
.doc .dname{font-size:13.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.doc .dsize{font-size:11.5px;color:var(--meta);margin-top:2px;direction:ltr;text-align:right}
.doc a{color:inherit;text-decoration:none}
/* date chip + system */
.chip{display:flex;justify-content:center;padding:8px 0 6px}
.chip span{background:var(--chip);color:var(--chiptxt);font-size:12.4px;line-height:15px;
  padding:5px 12px;border-radius:7px;box-shadow:var(--shadow)}
.sys{display:flex;justify-content:center;padding:3px 24px}
.sys span{max-width:88%;background:var(--sys);color:var(--systxt);font-size:12.4px;line-height:16px;
  padding:5px 12px;border-radius:7px;box-shadow:var(--shadow);text-align:center}
.hl{animation:hl 1.6s ease-out}
@keyframes hl{0%{background:rgba(0,168,132,.28)}100%{background:transparent}}
.row.hit .bubble{outline:2px solid #00A884;outline-offset:1px}
/* bottom bar */
#foot{flex:0 0 auto;display:flex;align-items:center;gap:6px;padding:6px 8px;
  background:var(--bar);padding-bottom:calc(6px + env(safe-area-inset-bottom))}
#foot .pill{flex:1;display:flex;align-items:center;gap:8px;background:var(--input);
  border-radius:22px;padding:8px 12px;color:#8696A0;font-size:14.5px;min-height:42px}
#foot .pill .ph{flex:1;opacity:.85}
#foot .pill svg{width:21px;height:21px;flex:0 0 auto;fill:#8696A0}
#foot .ico{width:36px;height:36px;display:grid;place-items:center;color:#54656F;border:0;
  background:none;padding:0}
html[data-theme="dark"] #foot .ico{color:#8696A0}
#foot .ico svg{width:22px;height:22px;fill:currentColor}
#foot .fab{width:46px;height:46px;border-radius:50%;background:#00A884;display:grid;
  place-items:center;flex:0 0 auto;border:0}
#foot .fab svg{width:22px;height:22px;fill:#fff}
/* scroll-to-bottom */
#jumpbar{flex:0 0 auto;display:flex;align-items:center;justify-content:space-between;
  gap:8px;padding:5px 10px;background:var(--bar);border-top:1px solid rgba(11,20,26,.06)}
#jumpbar .jb{display:flex;gap:6px}
#jumpbar button{width:30px;height:30px;border-radius:50%;background:var(--input);
  color:var(--chiptxt);border:0;display:grid;place-items:center;padding:0;cursor:pointer}
#jumpbar button:active{transform:scale(.94)}
#jumpbar svg{width:17px;height:17px;fill:currentColor}
#tofirst svg{transform:rotate(180deg)}
#daywrap{position:relative;display:inline-flex;align-items:center;gap:5px;height:30px;
  padding:0 10px;border-radius:15px;background:var(--input);color:var(--txt);
  font-size:11px;direction:ltr;cursor:pointer;overflow:hidden}
#daywrap svg{width:14px;height:14px;fill:var(--chiptxt);flex:0 0 auto}
#daylabel{white-space:nowrap}
#daypick{position:absolute;inset:0;width:100%;height:100%;opacity:0;border:0;
  padding:0;margin:0;cursor:pointer}
/* lightbox */
#lb{position:fixed;inset:0;background:rgba(0,0,0,.94);display:none;z-index:100;
  align-items:center;justify-content:center}
#lb.on{display:flex}
#lb img,#lb video{max-width:100%;max-height:100%;object-fit:contain}
#lb .close{position:absolute;top:12px;left:12px;color:#fff;background:none;border:0;
  font-size:26px;cursor:pointer}
/* big chats: keep the DOM light */
.row.media-row{contain-intrinsic-size:auto 260px}
@media (prefers-reduced-motion:reduce){.hl{animation:none}}
"""


# ------------------------------------------------------------------ helpers

ICON = {
    "back": '<path d="M9.6 2.4L4 8l5.6 5.6L11 12.2 6.8 8 11 3.8z"/>',
    "search": '<path d="M8.5 1a7.5 7.5 0 015.9 12.1l3.3 3.3-1.4 1.4-3.3-3.3A7.5 7.5 0 118.5 1zm0 2a5.5 5.5 0 100 11 5.5 5.5 0 000-11z"/>',
    "video": '<path d="M2 4.5h9.5v7H2zM12.5 7l3.5-2v6l-3.5-2z"/>',
    "call": '<path d="M4.2 1.5l2 2-.9 1.6c.9 2 2.5 3.6 4.5 4.5l1.6-.9 2 2-.8 2.3c-.2.6-.8 1-1.4.9C6.7 12.9 3.1 9.3 2.2 4.7c-.1-.6.2-1.2.8-1.4z"/>',
    "more": '<path d="M8 3.2a1.4 1.4 0 110-2.8 1.4 1.4 0 010 2.8zm0 5.2a1.4 1.4 0 110-2.8 1.4 1.4 0 010 2.8zm0 5.2a1.4 1.4 0 110-2.8 1.4 1.4 0 010 2.8z"/>',
    "emoji": '<path d="M8 1a7 7 0 100 14A7 7 0 008 1zm0 2a5 5 0 015 5 5 5 0 01-10 0 5 5 0 015-5zM5.8 6a.9.9 0 100 1.8A.9.9 0 005.8 6zm4.4 0a.9.9 0 100 1.8.9.9 0 000-1.8zM4.9 9.2a3.6 3.6 0 006.2 0z"/>',
    "clip": '<path d="M11.5 4.3L6.1 9.7a1.2 1.2 0 001.7 1.7l5.4-5.4a2.6 2.6 0 00-3.7-3.7L3.6 8.2a4 4 0 005.7 5.7l4.4-4.4-1.4-1.4-4.4 4.4a2 2 0 01-2.9-2.9l5.9-5.9a.6.6 0 01.9.9z"/>',
    "camera": '<path d="M5.5 3l.9-1.4h3.2l.9 1.4H13a1.4 1.4 0 011.4 1.4v7.2A1.4 1.4 0 0113 13H3a1.4 1.4 0 01-1.4-1.4V4.4A1.4 1.4 0 013 3zm2.5 2.6a3.4 3.4 0 100 6.8 3.4 3.4 0 000-6.8z"/>',
    "mic": '<path d="M8 1.6a2.2 2.2 0 012.2 2.2v3.6a2.2 2.2 0 11-4.4 0V3.8A2.2 2.2 0 018 1.6zM4 7.4a4 4 0 108 0h1.4a5.4 5.4 0 01-4.7 5.4v1.8H7.3v-1.8A5.4 5.4 0 012.6 7.4z"/>',
    "play": '<path d="M4 2.4l9 5.6-9 5.6z"/>',
    "pause": '<path d="M4 2.5h3v11H4zM9 2.5h3v11H9z"/>',
    "down": '<path d="M8 12.2L2.6 6.8l1.4-1.4L7 8.4V1.5h2v6.9l3-3 1.4 1.4z"/>',
    "photo": '<path d="M2 2.5h12v11H2zm1.6 1.6v6.3l2.7-3 2 2.2 2.2-2.6 2.1 2.4V4.1zM5.4 4a1.3 1.3 0 110 2.6 1.3 1.3 0 010-2.6z"/>',
    "doc": '<path d="M4 1.5h5l3.4 3.4v9.6H4zM9 2.4v3h3"/>',
    "sticker": '<path d="M8 1.2a6.8 6.8 0 100 13.6A6.8 6.8 0 008 1.2zm-2.6 4a1 1 0 110 2 1 1 0 010-2zm5.2 0a1 1 0 110 2 1 1 0 010-2zM4.7 9.3h6.6a3.4 3.4 0 01-6.6 0z"/>',
    "clock": '<path d="M8 1a7 7 0 100 14A7 7 0 008 1zm0 2.2a4.8 4.8 0 110 9.6 4.8 4.8 0 010-9.6zM7 4.6h1.6v4l3 1.8-.8 1.3L7 9.4z"/>',
    "check1": '<path d="M11.4 1.6L4.6 9.3 1.9 6.5 0.4 8l4.2 4.4L12.9 3z"/>',
    "dl": '<path d="M8 1.5v7.6l2.8-2.8 1.2 1.2L8 11.5 4 7.5l1.2-1.2L8 9.1V1.5zM2.5 12.5h11V14h-11z"/>',
}

AR_DELETED = "أنت حذفت هذه الرسالة"
AR_SYS = {
    "your security code with ": "اتغير كود الأمان بتاعك مع ",
    "changed. tap to learn more.": ". اضغط للمعرفة",
}
AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو",
             "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
AR_DAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]


def icon(name, cls=""):
    return f'<svg class="{cls}" viewBox="0 0 16 16" aria-hidden="true">{ICON[name]}</svg>'


def esc(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


URL_RE = re.compile(r"(https?://[^\s<>\"']+)")
EMOJI_RE = re.compile(
    "^(?:[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF"
    "\U00002B00-\U00002BFF\uFE0F\u200D\s]{1,8})$")


def linkify(text):
    out, pos = [], 0
    for m in URL_RE.finditer(text):
        out.append(esc(text[pos:m.start()]))
        u = m.group(1)
        out.append(f'<a href="{esc(u)}" target="_blank" rel="noopener">{esc(u)}</a>')
        pos = m.end()
    out.append(esc(text[pos:]))
    return "".join(out)


def fmt_time(t: dt.datetime) -> str:
    h = t.hour % 12 or 12
    ap = "ص" if t.hour < 12 else "م"
    return f"{h}:{t.minute:02d} {ap}"


def fmt_day(d: dt.date, today: dt.date) -> str:
    delta = (today - d).days
    if delta == 0:
        return "اليوم"
    if delta == 1:
        return "أمس"
    if 1 < delta < 7:
        return AR_DAYS[d.weekday()]
    return f"{d.day} {AR_MONTHS[d.month - 1]} {d.year}"


def fmt_dur(sec):
    if not sec:
        return "0:00"
    sec = int(round(sec))
    return f"{sec // 60}:{sec % 60:02d}"


def fmt_size(n):
    if not n:
        return ""
    for unit in ("بايت", "ك.ب", "م.ب", "ج.ب"):
        if n < 1024 or unit == "ج.ب":
            return f"{n:.0f} {unit}" if unit == "بايت" else f"{n:.1f} {unit}"
        n /= 1024.0


# --------------------------------------------------------------- rendering

def mchip(md, out):
    """Placeholder chip used when the media file itself is not in the export."""
    kind = md["kind"]
    name = md.get("name") or {"image": "صورة", "sticker": "ملصق", "video": "فيديو",
                              "voice": "رسالة صوتية", "audio": "مقطع صوتي",
                              "document": "مستند"}.get(kind, "ملف")
    label = {"image": "صورة", "sticker": "ملصق", "video": "فيديو", "voice": "رسالة صوتية",
             "audio": "مقطع صوتي", "document": "مستند"}.get(kind, "ملف")
    ic = {"image": "photo", "sticker": "sticker", "video": "video",
          "voice": "mic", "audio": "mic", "document": "doc"}.get(kind, "doc")
    return (f'<div class="mchip {kind}">{icon(ic, "mi")}'
            f'<div class="mt"><b dir="ltr">{esc(name)}</b>'
            f'<span>{label} · الملف مش مرفق مع التصدير</span></div></div>')


def bubble_inner(m, out, ctx):
    md = m.get("media")
    if md and md.get("lazy_full") and not md.get("data"):
        md["data"] = lazy_uri(ctx, md)
    parts = []
    if md:
        kind = md["kind"]
        if md.get("data") and kind in ("image", "sticker"):
            wh = f' width="{md["w"]}" height="{md["h"]}"' if md.get("w") else ""
            box = "media sticker-media" if kind == "sticker" else "media"
            parts.append(f'<div class="{box}"><img src="{md["data"]}" alt=""{wh} '
                         f'loading="lazy" decoding="async" data-full="{md["data"]}" '
                         f'data-kind="image"></div>')
        elif md.get("poster") and kind == "video":
            playable = "1" if md.get("data") else "0"
            wh = f' width="{md["w"]}" height="{md["h"]}"' if md.get("w") else ""
            parts.append(f'<div class="media video"><img src="{md["poster"]}" alt=""{wh} '
                         f'loading="lazy" decoding="async" data-full="{md.get("data") or md["poster"]}" '
                         f'data-kind="video" data-play="{playable}">'
                         f'<div class="playov"><i>{icon("play")}</i></div></div>')
            if md.get("dur"):
                parts.append(f'<div class="vlen">{icon("clock")}{fmt_dur(md["dur"])}</div>')
        elif md.get("data") and kind in ("voice", "audio"):
            bars = "".join(f'<i style="height:{int(v*100)}%"></i>' for v in md["wave"])
            parts.append(f'<div class="vn"><div class="mic">{icon("mic")}</div>'
                         f'<button class="play" data-src="{md["data"]}">{icon("play")}</button>'
                         f'<div class="wave">{bars}</div>'
                         f'<span class="dur">{fmt_dur(md["dur"])}</span></div>')
        elif kind == "document":
            ext = (md.get("ext") or "").lstrip(".").lower() or "file"
            nm = md.get("name") or "ملف"
            size = fmt_size(md.get("size"))
            link = (f'<a href="{md["data"]}" download="{esc(nm)}">' if md.get("data") else "<span>")
            close = "</a>" if md.get("data") else "</span>"
            parts.append(f'{link}<div class="doc"><div class="dic {esc(ext[:4])}">'
                         f'{esc(ext[:4].upper())}</div><div class="dinfo">'
                         f'<div class="dname" dir="ltr">{esc(nm)}</div>'
                         f'<div class="dsize">{esc(size)}</div></div></div>{close}')
        else:
            parts.append(mchip(md, out))
        if m.get("caption"):
            parts.append(f'<div class="cap" dir="auto">{linkify(m["caption"])}</div>')
    if m.get("text") and not md and m.get("deleted"):
        label = AR_DELETED if out else "تم حذف هذه الرسالة"
        parts.append(f'<span class="txt del" dir="auto">'
                     f'<span class="no">&#8856;</span>{label}</span>')
    elif m.get("text") and not md:
        big = " big" if EMOJI_RE.match(m["text"]) else ""
        parts.append(f'<span class="txt{big}" dir="auto">{linkify(m["text"])}</span>')
    elif m.get("text") and md and m["text"] != m.get("caption"):
        parts.append(f'<span class="txt" dir="auto">{linkify(m["text"])}</span>')

    tick = ""
    if out:
        tick = '<span class="tk"><svg viewBox="0 0 17 11"><use href="#ck2"/></svg></span>' 
    has_text = bool(m.get("text") or m.get("caption"))
    mcls = "meta" + (" block" if not has_text or md and md["kind"] == "sticker" else "")
    if m.get("read"):
        mcls += " read"
    parts.append(f'<span class="{mcls}">{fmt_time(m["ts"])}{tick}</span>')
    return "".join(parts)


CSS2 = r"""
/* media placeholder chip (used when the export has no media files) */
.mchip{display:flex;align-items:center;gap:9px;min-width:180px;max-width:290px;
  padding:8px 10px;margin:1px -3px;border-radius:7px;background:rgba(11,20,26,.055)}
html[data-theme="dark"] .mchip{background:rgba(255,255,255,.07)}
.mchip .mi{width:20px;height:20px;flex:0 0 auto;fill:var(--meta);opacity:.9}
.mchip .mt{min-width:0}
.mchip b{display:block;font-size:12.5px;font-weight:500;line-height:16px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--txt);direction:ltr;text-align:right}
.mchip span{display:block;font-size:11px;line-height:15px;color:var(--meta)}
.txt.big{font-size:38px;line-height:46px}
.vlen{display:flex;align-items:center;gap:3px;font-size:11px;color:#fff;white-space:nowrap;
  position:absolute;top:6px;inset-inline-start:6px;background:rgba(11,20,26,.45);
  padding:1px 6px;border-radius:10px;direction:ltr}
.vlen svg{width:11px;height:11px;flex:0 0 auto;fill:#fff}
.txt.del{font-style:italic;color:var(--meta)}
.txt.del .no{display:inline-block;width:14px;height:14px;border:1.4px solid var(--meta);
  border-radius:50%;line-height:11px;text-align:center;font-size:10px;margin-inline-end:5px}
"""

JS = r"""
(function(){
  var chat=document.getElementById('chat');
  var root=document.documentElement;
  try{var th=localStorage.getItem('wa-theme'); if(th) root.setAttribute('data-theme',th);}catch(e){}

  function toBottom(smooth){chat.scrollTo({top:chat.scrollHeight,behavior:smooth?'smooth':'auto'});}
  function jumpDate(dstr){
    var c=document.querySelector('.chip[data-date="'+dstr+'"]');
    if(!c) return false;
    var top=c.getBoundingClientRect().top-chat.getBoundingClientRect().top+chat.scrollTop-70;
    chat.scrollTo({top:Math.max(0,top),behavior:'auto'}); return true;
  }
  var h=(location.hash||'').match(/^#d=(\d{4}-\d{2}-\d{2})$/);
  if(h){ setTimeout(function(){jumpDate(h[1]);},30); }
  else { requestAnimationFrame(function(){toBottom(false);requestAnimationFrame(function(){toBottom(false);});}); }

  /* theme */
  var tb=document.getElementById('themebtn');
  if(tb) tb.onclick=function(){
    var d=root.getAttribute('data-theme')==='dark'?'light':'dark';
    root.setAttribute('data-theme',d);
    try{localStorage.setItem('wa-theme',d);}catch(e){}
  };

  /* search */
  var sb=document.getElementById('searchbar'), q=document.getElementById('q'),
      cnt=document.getElementById('qcount'), sbtn=document.getElementById('searchbtn');
  var hits=[], hi=-1;
  function norm(s){return (s||'').toLowerCase();}
  function openSearch(){
    sb.classList.toggle('on');
    if(sb.classList.contains('on')) setTimeout(function(){q.focus();},30);
  }
  if(sbtn) sbtn.onclick=openSearch;
  var xb=document.getElementById('qx');
  if(xb) xb.onclick=function(){sb.classList.remove('on');hits=[];hi=-1;clearHits();};

  function clearHits(){document.querySelectorAll('.row.hit').forEach(function(e){e.classList.remove('hit');});}
  function jump(el){
    var top=el.getBoundingClientRect().top - chat.getBoundingClientRect().top + chat.scrollTop - 120;
    chat.scrollTo({top:Math.max(0,top),behavior:'auto'});
    el.classList.add('hl'); setTimeout(function(){el.classList.remove('hl');},1700);
  }
  function parseDate(v){
    v=v.trim();
    var m=v.match(/^(\d{1,4})[\/\-.](\d{1,2})(?:[\/\-.](\d{2,4}))?$/);
    if(!m) return null;
    var a=+m[1],b=+m[2],y=m[3]?+m[3]:null;
    var d,mo;
    if(a>31){ y=a; mo=b; d=+m[3]||1; }
    else if(m[3]){ d=a; mo=b; }
    else { d=a; mo=b; }
    if(m[3]&&m[3].length===4&&a>31){d=b;mo=a;y=+m[3];}
    if(y&&y<100) y+=2000;
    return {d:d,mo:mo,y:y};
  }
  function run(){
    var v=q.value.trim();
    if(!v){cnt.textContent='';return;}
    var pd=parseDate(v);
    if(pd){
      var chips=[].slice.call(document.querySelectorAll('.chip[data-date]'));
      var want=pd.y?[pd.y,pd.mo,pd.d]:[null,pd.mo,pd.d];
      var found=chips.filter(function(c){
        var p=c.dataset.date.split('-').map(Number);
        return p[1]===want[1]&&p[2]===want[2]&&(!want[0]||p[0]===want[0]);
      });
      if(found.length){jump(found[0]);cnt.textContent='تاريخ';}
      else cnt.textContent='مفيش';
      return;
    }
    var needle=norm(v);
    hits=[].slice.call(document.querySelectorAll('.row')).filter(function(r){
      var t=r.textContent; return t && norm(t).indexOf(needle)>=0;
    });
    hi=-1; clearHits();
    if(!hits.length){cnt.textContent='0/0';return;}
    step(1);
  }
  function step(dir){
    if(!hits.length) return;
    hi=(hi+dir+hits.length)%hits.length;
    clearHits(); hits[hi].classList.add('hit'); jump(hits[hi]);
    cnt.textContent=(hi+1)+'/'+hits.length;
  }
  q.addEventListener('keydown',function(e){
    if(e.key==='Enter'){e.preventDefault(); if(e.shiftKey) step(-1); else run();}
    if(e.key==='Escape'){sb.classList.remove('on');}
  });

  /* lightbox */
  var lb=document.getElementById('lb'), lbc=document.getElementById('lbcontent');
  function closeLb(){lb.classList.remove('on'); lbc.innerHTML='';}
  lb.onclick=function(e){if(e.target===lb||e.target.className==='close')closeLb();};
  document.addEventListener('keydown',function(e){if(e.key==='Escape')closeLb();});
  document.addEventListener('click',function(e){
    var img=e.target.closest('.media img');
    if(!img) return;
    var kind=img.dataset.kind, src=img.dataset.full;
    if(kind==='video'&&img.dataset.play==='1'){
      lbc.innerHTML='<video src="'+src+'" controls autoplay playsinline></video>';
    }else{
      lbc.innerHTML='<img src="'+src+'" alt="">';
    }
    lb.classList.add('on');
  });

  /* voice notes */
  var playing=null;
  document.addEventListener('click',function(e){
    var b=e.target.closest('.vn .play'); if(!b) return;
    var src=b.dataset.src, bars=b.parentNode.querySelectorAll('.wave i');
    if(playing&&playing.btn===b){ if(playing.audio.paused){playing.audio.play();} else {playing.audio.pause();} return; }
    if(playing){playing.audio.pause();}
    var a=new Audio(src); playing={audio:a,btn:b,bars:bars};
    b.innerHTML='<svg viewBox="0 0 16 16"><path d="M4 2.5h3v11H4zM9 2.5h3v11H9z"/></svg>';
    a.play().catch(function(){});
    a.ontimeupdate=function(){
      var p=a.duration?a.currentTime/a.duration:0;
      for(var i=0;i<bars.length;i++) bars[i].classList.toggle('on', i/bars.length<=p);
    };
    a.onended=function(){
      b.innerHTML='<svg viewBox="0 0 16 16"><path d="M4 2.4l9 5.6-9 5.6z"/></svg>';
      for(var i=0;i<bars.length;i++) bars[i].classList.remove('on');
      playing=null;
    };
  });

  /* jump to the very first / very last message (works with the day blocks) */
  var tb2=document.getElementById('tobot');
  tb2.onclick=function(){chat.scrollTo({top:chat.scrollHeight,behavior:'auto'});};
  var tf=document.getElementById('tofirst');
  if(tf) tf.onclick=function(){chat.scrollTo({top:0,behavior:'auto'});};
  var dp=document.getElementById('daypick');
  if(dp){
    var dl=document.getElementById('daylabel');
    dp.onchange=function(){
      if(!dp.value) return;
      var p=dp.value.split('-');
      if(dl) dl.textContent=p[2]+'/'+p[1]+'/'+p[0];
      jumpDate(dp.value);
    };
  }
})();
"""

HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl" data-theme="__THEME__"__WALLCLS__>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>__TITLE__</title>
<style>__CSS__</style>
</head>
<body>
<svg class="defs" aria-hidden="true" width="0" height="0" style="position:absolute"><defs>
<symbol id="ck2" viewBox="0 0 17 11"><path d="M1 6.1l3.1 3.1L11.4 1.5" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"/><path d="M6.3 9.2l.6.6L15.9 1.5" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"/></symbol>
<symbol id="ck1" viewBox="0 0 17 11"><path d="M1 6.1l3.1 3.1L11.4 1.5" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"/></symbol>
</defs></svg>
<div id="phone">
  <header id="hdr">
    <button class="ico" id="back" aria-label="رجوع">__I_BACK__</button>
    <div id="avatar">__AVATAR__</div>
    <div id="who"><b>__NAME__</b><span>__SUB__</span></div>
    <button class="ico" aria-label="فيديو">__I_VIDEO__</button>
    <button class="ico" aria-label="اتصال">__I_CALL__</button>
    <button class="ico" id="searchbtn" aria-label="بحث">__I_SEARCH__</button>
    <button class="ico" id="themebtn" aria-label="الوضع الليلي">__I_MORE__</button>
  </header>
  <div id="searchbar">
    <input id="q" type="search" inputmode="search" placeholder="ابحث في المحادثة أو اكتب تاريخ (26/12/2026)">
    <span class="cnt" id="qcount"></span>
    <button class="x" id="qx" aria-label="إغلاق">&times;</button>
  </div>
  <div id="chat">
__BANNER__
__ROWS__
  </div>
  <div id="jumpbar">
    <div class="jb">
      <button id="tofirst" aria-label="أول الرسائل">__I_DOWN__</button>
      <button id="tobot" aria-label="آخر الرسائل">__I_DOWN__</button>
    </div>
    <label id="daywrap" title="من __DRANGE__">
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 1v1.6H3.2A1.2 1.2 0 002 3.8v9A1.2 1.2 0 003.2 14h9.6A1.2 1.2 0 0014 12.8v-9a1.2 1.2 0 00-1.2-1.2H11V1h-1.5v1.6h-3V1zm7.5 5v6.3H3.5V6z"/></svg>
      <span id="daylabel">__DRANGE__</span>
      <input type="date" id="daypick" aria-label="انتقل إلى يوم" min="__DMIN__" max="__DMAX__">
    </label>
  </div>
  <footer id="foot">
    <div class="pill"><span class="ph">رسالة</span>__I_EMOJI__</div>
    <button class="ico">__I_CLIP__</button>
    <button class="ico">__I_CAM__</button>
    <button class="fab" aria-label="تسجيل صوتي">__I_MIC__</button>
  </footer>
</div>
<div id="lb"><button class="close" aria-label="إغلاق">&times;</button><div id="lbcontent"></div></div>
<script>__JS__</script>
</body>
</html>
"""


def iter_rows(msgs, me, opts):
    """Yield the chat HTML one day at a time, so a 27k-message chat never sits in memory."""
    today = dt.date.today()
    prev, last_date = None, None
    lazy = getattr(opts, "lazy", False)
    n_senders = len({m["sender"] for m in msgs if m["sender"]})
    buf, day_msgs = [], []

    def flush():
        nonlocal buf, day_msgs
        buf.append("</section>")
        chunk = "\n".join(buf)
        buf = []
        if lazy:
            for mm in day_msgs:
                if mm.get("media"):
                    mm["media"].pop("data", None)
        day_msgs = []
        return chunk

    for i, m in enumerate(msgs):
        d = m["ts"].date()
        if last_date is None or d != last_date:
            if last_date is not None:
                yield flush()
            buf.append(f'<section class="daysec" data-day="{d.isoformat()}">')
            buf.append(f'<div class="chip" data-date="{d.isoformat()}">'
                       f'<span dir="auto">{fmt_day(d, today)}</span></div>')
        last_date = d
        day_msgs.append(m)
        is_out = (me is not None and m["sender"] == me)
        if is_out and opts.ticks == "blue":
            m["read"] = True
        if m["system"]:
            txt = m["text"] or ""
            low = txt.lower()
            if "end-to-end encrypted" in low or "مشفرة" in txt:
                txt = "الرسائل والمكالمات مشفّرة من طرف إلى طرف. مفيش حد برّه المحادثة يقدر يقراها أو يسمعها."
            elif low.startswith("your security code with") and low.endswith("tap to learn more."):
                who = txt[len("Your security code with "):-len(" changed. Tap to learn more.")]
                txt = f"اتغير كود الأمان بتاعك مع {who}. اضغط للمعرفة."
            buf.append(f'<div class="sys"><span dir="auto">{linkify(txt)}</span></div>')
            prev = None
            continue
        new_group = (prev is None or prev["sender"] != m["sender"] or
                     (m["ts"] - prev["ts"]).total_seconds() > 600 or
                     prev["ts"].date() != d or prev["system"])
        side = "out" if is_out else "in"
        cls = f"row {side}" + ("" if new_group else " nogap")
        if m.get("media") and m["media"]["kind"] == "sticker":
            cls += " sticker"
        if new_group and i:
            cls += " gap"
        inner = bubble_inner(m, is_out, opts)
        sender_html = ""
        if n_senders > 2 and not is_out:
            sender_html = f'<div class="sender">{esc(m["sender"] or "")}</div>'
        bcls = "bubble" + (" tail" if new_group else "")
        buf.append(f'<div class="{cls}">'
                   f'<div class="{bcls}">{sender_html}{inner}'
                   f'</div></div>')
        prev = m
    if last_date is not None:
        yield flush()


def zip_bundle(root: Path, dst: Path):
    """Zip the folder (with its own name at the top) so a phone's Files app extracts it cleanly."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    top = root.name
    stored = {".jpg", ".jpeg", ".webp", ".png", ".mp4", ".opus", ".ogg", ".mp3",
              ".aac", ".pdf", ".zip", ".vcf"}
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            arc = f"{top}/{f.relative_to(root).as_posix()}"
            ct = zipfile.ZIP_STORED if f.suffix.lower() in stored else zipfile.ZIP_DEFLATED
            z.write(f, arc, compress_type=ct)
    return dst.stat().st_size


# --------------------------------------------------------------------- main

def find_chat_txt(paths):
    cands = [p for p in paths if Path(p).name.lower().endswith(".txt")
             and not Path(p).name.startswith(".")]
    for p in cands:
        if Path(p).name.lower() in ("_chat.txt",):
            return p
    for p in cands:
        if "whatsapp chat" in Path(p).name.lower() or "chat" in Path(p).name.lower():
            return p
    return cands[0] if cands else None


def read_text(path: Path) -> str:
    data = path.read_bytes()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    if data[:3] == b"\xef\xbb\xbf":
        data = data[3:]
    return data.decode("utf-8", errors="replace")


def clean_contact(name: str) -> str:
    s = re.sub(r"^whatsapp chat with\s*", "", name, flags=re.I)
    s = re.sub(r"^whatsapp chat\s*[-–]\s*", "", s, flags=re.I)
    s = re.sub(r"\.[a-z0-9]+$", "", s, flags=re.I)
    s = re.sub(r"[-_][0-9a-f]{6,}$", "", s, flags=re.I)
    return s.strip(" -_") or "WhatsApp"


def base_name(s: str) -> str:
    """Drop emoji/punctuation so 'Contact 💗' and 'Contact' compare equal."""
    return "".join(c for c in unicodedata.normalize("NFKC", s or "")
                   if not unicodedata.category(c).startswith(("So", "Sk", "Mn"))).strip().lower()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Render a WhatsApp export to one offline HTML page.")
    ap.add_argument("input", help="export .zip, folder, or the _chat.txt itself")
    ap.add_argument("-o", "--out", help="output .html (default: <input>.html)")
    ap.add_argument("--me", help="sender name that is 'me' (outgoing)")
    ap.add_argument("--contact", help="name shown in the header")
    ap.add_argument("--theme", default="dark", choices=["light", "dark"],
                    help="theme the page opens in (default dark)")
    ap.add_argument("--title", help="page title (default: contact name)")
    ap.add_argument("--date-order", default="auto", choices=["auto", "dmy", "mdy"])
    ap.add_argument("--max-image", type=int, default=None,
                    help="long edge for photos (default 1280 inline, 1024 bundle)")
    ap.add_argument("--image-quality", type=int, default=None,
                    help="JPEG quality (default 84 inline, 70 bundle)")
    ap.add_argument("--wallpaper", metavar="IMAGE",
                    help="photo to use as the chat wallpaper (dimmed scrim on top)")
    ap.add_argument("--bundle", metavar="DIR",
                    help="write a folder she can zip/extract: index.html + media/ + originals/")
    ap.add_argument("--zip", dest="zip_path", metavar="PATH", help="also zip the bundle to PATH")
    ap.add_argument("--no-originals", action="store_true",
                    help="bundle only: skip the originals/ folder (full-size photos)")
    ap.add_argument("--max-video-mb", type=float, default=None)
    ap.add_argument("--video-fit-mb", type=float, default=0,
                    help="re-encode videos larger than this so each fits under it")
    ap.add_argument("--max-audio-mb", type=float, default=8)
    ap.add_argument("--max-doc-mb", type=float, default=2)
    ap.add_argument("--embed-docs", action="store_true")
    ap.add_argument("--no-video", action="store_true")
    ap.add_argument("--max-messages", type=int, default=0)
    ap.add_argument("--ticks", default="blue", choices=["blue", "gray"])
    ap.add_argument("--no-media", action="store_true", help="ignore media files, show placeholders")
    ap.add_argument("--from", dest="from_date", metavar="YYYY-MM-DD",
                    help="only messages on or after this date")
    ap.add_argument("--to", dest="to_date", metavar="YYYY-MM-DD",
                    help="only messages on or before this date")
    ap.add_argument("--no-cv", action="store_true",
                    help="disable content-visibility on day blocks (small pages render fully)")
    ap.add_argument("--banner", metavar="TEXT",
                    help="line pinned at the top of the chat (e.g. part 1 of 9)")
    a = ap.parse_args(argv)

    if a.max_image is None:
        a.max_image = 1024 if a.bundle else 1280
    if a.image_quality is None:
        a.image_quality = 70 if a.bundle else 84
    if a.max_video_mb is None:
        a.max_video_mb = 60 if a.bundle else 16
    if a.no_originals:
        a.no_originals = True

    src = Path(a.input).expanduser()
    if not src.exists():
        sys.exit(f"not found: {src}")

    store, zf, chat_txt = None, None, None
    tmpdir = None
    if src.is_dir():
        chat_txt = find_chat_txt([str(p) for p in src.rglob("*") if p.is_file()])
        store, zf = MediaStore.from_dir(src)
    elif src.suffix.lower() in (".txt", ".text"):
        chat_txt = str(src)
    else:
        zf_obj = zipfile.ZipFile(src)
        names = zf_obj.namelist()
        inner = find_chat_txt(names)
        if not inner:
            sys.exit("no chat .txt inside the zip")
        tmpdir = tempfile.mkdtemp(prefix="wa_")
        zf_obj.extract(inner, tmpdir)
        chat_txt = os.path.join(tmpdir, inner)
        store, zf = MediaStore.from_zip(src)
    if not chat_txt:
        sys.exit("could not find the chat text file")

    text = read_text(Path(chat_txt))
    msgs, senders, order = parse_export(text, a.date_order)
    if a.max_messages:
        msgs = msgs[:a.max_messages]
    if a.from_date or a.to_date:
        def _pd(v, end=False):
            v = v.strip().replace(" ", "T")
            if "T" in v:
                return dt.datetime.fromisoformat(v)
            y, m, d = (int(x) for x in v.split("-"))
            return dt.datetime(y, m, d, 23, 59, 59) if end else dt.datetime(y, m, d, 0, 0, 0)
        lo = _pd(a.from_date) if a.from_date else None
        hi = _pd(a.to_date, True) if a.to_date else None
        msgs = [m for m in msgs
                if (lo is None or m["ts"] >= lo) and (hi is None or m["ts"] <= hi)]
        if not msgs:
            sys.exit("no messages in that date range")

    contact = a.contact or clean_contact(Path(chat_txt).stem)
    # who is "me"?
    me = a.me
    if not me and len(senders) == 2:
        cb = base_name(contact)
        others = [s for s in senders if base_name(s) != cb]
        me = others[0] if len(others) == 1 else max(senders, key=senders.get)
    elif not me and senders:
        me = max(senders, key=senders.get)

    bundle = Bundle(Path(a.bundle), originals=not a.no_originals) if a.bundle else None
    a.lazy = bundle is None
    a.store = store

    stats = {"found": 0, "missing": 0}
    if store and not a.no_media:
        stats = attach_media(msgs, store, a, bundle)
    else:
        for m in msgs:
            if m.get("media"):
                m["media"]["missing"] = True
                stats["missing"] += 1

    wall_url = ""
    if a.wallpaper:
        try:
            wb = Path(a.wallpaper).read_bytes()
        except Exception as exc:
            sys.exit(f"cannot read wallpaper: {exc}")
        wout, wmime, _w, _h = image_bytes(wb, 1440, 82)
        if bundle:
            wall_url = bundle.put("wallpaper", "wallpaper.jpg", wout, ".jpg")
        else:
            wall_url = "data:" + wmime + ";base64," + base64.b64encode(wout).decode()
        print(f"wallpaper     : {a.wallpaper} -> {len(wout) / 1024:.0f} KB")

    if wall_url:
        wall_light = ("linear-gradient(rgba(255,255,255,.42),rgba(255,255,255,.42)),"
                      f"url('{wall_url}')")
        wall_dark = ("linear-gradient(rgba(11,20,26,.30),rgba(11,20,26,.30)),"
                     f"url('{wall_url}')")
        css = (CSS.replace("__DOODLE_LIGHT__", wall_light)
                  .replace("__DOODLE_DARK__", wall_dark)) + CSS2
    else:
        css = (CSS.replace("__DOODLE_LIGHT__", doodle_svg("rgba(11,20,26,.105)"))
                  .replace("__DOODLE_DARK__", doodle_svg("rgba(255,255,255,.085)"))) + CSS2
    if getattr(a, "no_cv", False):
        css += ".daysec{content-visibility:visible!important;contain:none!important}\n"
    css += """
.partbanner{position:sticky;top:0;z-index:7;margin:8px auto 12px;max-width:90%;
  background:var(--chip,#182229);color:var(--sec,#8696a0);
  font:600 12.5px/1.6 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  padding:7px 12px;border-radius:9px;text-align:center;
  box-shadow:0 1px 3px rgba(0,0,0,.35)}
"""
    title = a.title or contact
    banner_html = (f'<div class="partbanner" dir="auto">{esc(a.banner)}</div>'
                   if getattr(a, "banner", None) else "")
    av = esc(contact.strip()[:1] or "؟")
    def dmy(d):
        return d.strftime("%d/%m/%Y")
    drange = (dmy(msgs[0]["ts"].date()) + " – " + dmy(msgs[-1]["ts"].date())) if msgs else ""
    dmin = msgs[0]["ts"].date().isoformat() if msgs else ""
    dmax = msgs[-1]["ts"].date().isoformat() if msgs else ""

    def fill(t):
        return (t.replace("__CSS__", css).replace("__JS__", JS)
            .replace("__WALLCLS__", ' class="wall"' if wall_url else "")
            .replace("__NAME__", esc(contact))
            .replace("__SUB__", "متصل الآن").replace("__TITLE__", esc(title))
            .replace("__THEME__", a.theme).replace("__AVATAR__", av)
            .replace("__I_SEARCH__", icon("search")).replace("__I_BACK__", icon("back")).replace("__I_VIDEO__", icon("video"))
            .replace("__I_CALL__", icon("call")).replace("__I_MORE__", icon("more"))
            .replace("__I_DOWN__", icon("down")).replace("__I_EMOJI__", icon("emoji"))
            .replace("__I_CLIP__", icon("clip")).replace("__I_CAM__", icon("camera"))
            .replace("__I_MIC__", icon("mic"))
            .replace("__DMIN__", dmin).replace("__DMAX__", dmax)
            .replace("__DRANGE__", drange)
            .replace("__BANNER__", banner_html))

    if bundle:
        out = Path(a.bundle) / "index.html"
    else:
        out = Path(a.out) if a.out else src.with_suffix(".html")
    out.parent.mkdir(parents=True, exist_ok=True)
    head_t, tail_t = HTML.split("__ROWS__")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(fill(head_t))
        for chunk in iter_rows(msgs, me, a):
            fh.write(chunk)
            fh.write("\n")
        fh.write(fill(tail_t))
    if zf:
        zf.close()
    if tmpdir:
        shutil.rmtree(tmpdir, ignore_errors=True)

    media_n = sum(1 for m in msgs if m.get("media"))
    print(f"messages      : {len(msgs)}")
    print(f"senders       : {', '.join(f'{k} ({v})' for k, v in sorted(senders.items(), key=lambda x: -x[1]))}")
    print(f"me / contact  : {me} / {contact}")
    print(f"date order    : {order}")
    print(f"media         : {media_n} refs, {stats['found']} files found, {stats['missing']} placeholders")
    print(f"output        : {out}  ({out.stat().st_size / 1048576:.1f} MB)")
    if bundle:
        folder = sum(f.stat().st_size for f in Path(a.bundle).rglob("*") if f.is_file())
        b = bundle.stats
        print(f"media/        : {b['files']} files, {b['media_bytes'] / 1048576:.1f} MB")
        if bundle.orig:
            print(f"originals/    : {b['orig_files']} files, {b['orig_bytes'] / 1048576:.1f} MB")
        print(f"folder total  : {folder / 1048576:.1f} MB")
        if a.zip_path:
            zs = zip_bundle(Path(a.bundle), Path(a.zip_path))
            print(f"zip           : {a.zip_path}  ({zs / 1048576:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
