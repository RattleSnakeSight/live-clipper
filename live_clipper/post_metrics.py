"""Post performance readings, imported from a local file, and the post data the learning reports read.

Import format: CSV with a header row, or JSON lines. One row is one reading of one post at one time.
  required   platform (youtube, tiktok, instagram, facebook, x), observed_at (ISO-8601 with a time zone, or
             epoch seconds), and an identity: post_id, or url, or clip_id
  optional   account_key (any stable label for the profile), language, clip_id, published_at, media_version
             (the render that was posted, when known), digest (SHA-256 of the posted file, from a confirmed
             receipt), source (metricool, youtube_api, manual, ...), source_ref
  metrics    views, likes, comments, shares, saves, reach, impressions, engaged_views, avg_watch_s,
             watch_time_s, completion_rate (0 to 1), stayed_rate (0 to 1, viewers who stayed to watch),
             hold_3s (0 to 1, still watching after three seconds), avg_view_pct (percent; above 100 with
             replays), followers_gained and subs_net (may be negative), duration_s. A blank or missing metric
             is unknown, never zero.
Nothing is fetched. Rows are stored append-only: importing the same file again adds nothing, and a changed
value for the same post, time and source is kept as another reading, never written over the first.

Posts are matched to the app's own published deliveries by post id or link at read time, so a later delivery
still matches an earlier import. A row whose post matches no delivery and names no clip is kept and listed as
unmatched, never guessed.

PostData(store) gives the winners module and the learning loops post_anchors, post_readings and post_proof.
It is a separate view on purpose: the live store does not carry them, so nothing here changes how clips are
ranked or posted.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .db import register_migrations

PLATFORMS = ("youtube", "tiktok", "instagram", "facebook", "x")
METRICS = ("views", "likes", "comments", "shares", "saves", "reach", "impressions", "engaged_views",
           "avg_watch_s", "watch_time_s", "completion_rate", "stayed_rate", "hold_3s", "avg_view_pct",
           "followers_gained", "subs_net", "duration_s")
SIGNED = ("followers_gained", "subs_net")       # net counts: may be negative
RATES = ("completion_rate", "stayed_rate", "hold_3s")  # shares of viewers: 0 to 1
MAX_ROWS = 200_000

register_migrations(
    "learn",
    [
        f"""
CREATE TABLE learn_posts (
  id INTEGER PRIMARY KEY, platform TEXT NOT NULL, post_key TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
  account_key TEXT NOT NULL DEFAULT '', language TEXT NOT NULL DEFAULT '', clip_id INTEGER, published_at REAL,
  media_version INTEGER, digest TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
  UNIQUE(platform, post_key));
CREATE TABLE learn_readings (
  id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL REFERENCES learn_posts(id), observed_at REAL NOT NULL,
  source TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '', {", ".join(f"{m} REAL" for m in METRICS)},
  fp TEXT NOT NULL, imported_at REAL NOT NULL, UNIQUE(post_id, observed_at, source, fp));
CREATE INDEX learn_readings_post ON learn_readings(post_id, observed_at);
CREATE TABLE learn_snapshots (
  id INTEGER PRIMARY KEY, at REAL NOT NULL, fingerprint TEXT NOT NULL, version TEXT NOT NULL,
  report TEXT NOT NULL);
CREATE TABLE learn_study (
  moment TEXT PRIMARY KEY, creator TEXT NOT NULL, arm TEXT NOT NULL, format_id TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL);
CREATE TABLE learn_study_renders (
  sha256 TEXT PRIMARY KEY, moment TEXT NOT NULL REFERENCES learn_study(moment), clip_id INTEGER NOT NULL,
  language TEXT NOT NULL, version INTEGER NOT NULL, arm TEXT NOT NULL, headline TEXT NOT NULL DEFAULT '',
  cue_s REAL, created_at REAL NOT NULL);
CREATE TABLE learn_study_pairs (
  id INTEGER PRIMARY KEY, first_post INTEGER NOT NULL, second_post INTEGER NOT NULL,
  first_moment TEXT NOT NULL, second_moment TEXT NOT NULL, discordant INTEGER NOT NULL,
  formed_at REAL NOT NULL);
CREATE TABLE learn_changes (
  id INTEGER PRIMARY KEY, loop_id TEXT NOT NULL, what TEXT NOT NULL, started_at REAL NOT NULL,
  baseline_snapshot INTEGER, created_at REAL NOT NULL);
""",
    ],
)


# ---------------------------------------------------------------- identities
def post_key(platform: str, post_id: str = "", url: str = "") -> str:
    """The platform's own post id, else the one in the link, else the link without query and slash."""
    if post_id:
        return str(post_id).strip()
    if not url:
        return ""
    u = urlsplit(url.strip())
    path = u.path.rstrip("/")
    if platform == "youtube":
        v = parse_qs(u.query).get("v")
        if v:
            return v[0]
        m = re.search(r"/(?:shorts|embed|live)/([\w-]+)$", path) or (
            re.fullmatch(r"/([\w-]{6,})", path) if u.netloc.endswith("youtu.be") else None)
        if m:
            return m.group(1)
    m = {"tiktok": r"/video/(\d+)$", "instagram": r"/(?:reels?|p|tv)/([\w-]+)$",
         "facebook": r"/(?:videos|reel)/(\d+)$", "x": r"/status/(\d+)$"}.get(platform)
    m = re.search(m, path) if m else None
    return m.group(1) if m else f"{u.netloc.lower().removeprefix('www.')}{path}"


def _time(v) -> float | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)) or re.fullmatch(r"\d+(\.\d+)?", str(v).strip()):
        x = float(v)
        if not math.isfinite(x):
            raise ValueError(f"not a time: {v}")
        return x
    d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError(f"time without a time zone: {v}")
    return d.timestamp()


def _digest(v) -> str:
    d = str(v or "").strip().lower()
    if d and not re.fullmatch(r"[0-9a-f]{64}", d):
        raise ValueError("digest must be a SHA-256 in hex")
    return d


def _version(v) -> int | None:
    if v in (None, ""):
        return None
    x = float(v)
    if not x.is_integer() or x < 1:
        raise ValueError(f"media_version must be a whole number from 1: {v}")
    return int(x)


def _num(v, signed: bool = False) -> float | None:
    if v in (None, ""):
        return None
    x = float(str(v).replace(",", "").strip())
    if x != x or x in (float("inf"), float("-inf")):
        raise ValueError(f"not a number: {v}")
    if x < 0 and not signed:
        raise ValueError(f"negative metric: {v}")
    return x


# ---------------------------------------------------------------- import
def _rows(path: Path) -> list:
    """The file's rows as dicts with lower-case keys; a JSON line that is not an object is kept as its error
    text (str) so only that row is rejected."""
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() in (".jsonl", ".json", ".ndjson"):
        rows = []
        for line in (x for x in text.splitlines() if x.strip()):
            try:
                rows.append(json.loads(line))
            except ValueError as e:
                rows.append(f"not JSON: {e}")
    else:
        rows = list(csv.DictReader(io.StringIO(text)))
    if len(rows) > MAX_ROWS:
        raise ValueError(f"more than {MAX_ROWS} rows")
    return [{str(k).strip().lower(): v for k, v in r.items() if k is not None} if isinstance(r, dict)
            else (r if isinstance(r, str) else "not an object") for r in rows]


RECEIPT = ("clip_id", "account_key", "language", "media_version", "digest", "published_at")


def parse(row: dict, receipt: bool = False) -> dict:
    """One import row checked and normalised. Raises ValueError with the reason. A receipt row (confirmed
    posts, imported apart from outcomes) needs every identity field and carries no metrics."""
    platform = str(row.get("platform") or "").strip().lower()
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}")
    if receipt:
        missing = [k for k in RECEIPT if row.get(k) in (None, "")]
        if missing or not (row.get("post_id") or row.get("url")):
            raise ValueError("a receipt needs " + ", ".join(missing or ["post_id or url"]))
        if any(row.get(m) not in (None, "") for m in METRICS):
            raise ValueError("a receipt carries no metrics: import readings separately")
        row = {**row, "observed_at": row["published_at"]}
    observed = _time(row.get("observed_at"))
    if observed is None:
        raise ValueError("no observed_at")
    clip = row.get("clip_id")
    clip = int(clip) if clip not in (None, "") else None
    url = str(row.get("url") or "").strip()
    key = post_key(platform, str(row.get("post_id") or ""), url)
    if not key and clip is None:
        raise ValueError("no post_id, url or clip_id")
    account = str(row.get("account_key") or "").strip()
    out = {"platform": platform, "post_key": key or f"clip:{clip}:{account}",
           "url": url, "account_key": account,
           "language": str(row.get("language") or "").strip().lower(), "clip_id": clip,
           "published_at": _time(row.get("published_at")), "observed_at": observed,
           "media_version": _version(row.get("media_version")), "digest": _digest(row.get("digest")),
           "source": str(row.get("source") or "manual").strip().lower(),
           "source_ref": str(row.get("source_ref") or "").strip()}
    out.update({m: _num(row.get(m), m in SIGNED) for m in METRICS})
    for m in RATES:
        if out[m] is not None and out[m] > 1:
            raise ValueError(f"{m} above 1")
    return out


def import_file(db, path: Path, dry_run: bool = False, receipt: bool = False) -> dict:
    """Read a local CSV or JSON-lines file into learn_posts / learn_readings. Returns counts and the rejected
    rows with their reasons (row numbers count from 1, after the header)."""
    added = same = 0
    rejected, parsed = [], []
    conflicts: list = []
    for i, row in enumerate(_rows(Path(path)), 1):
        try:
            if isinstance(row, str):
                raise ValueError(row)
            parsed.append({**parse(row, receipt), "row": i, "receipt": receipt})
        except (ValueError, TypeError, OverflowError) as e:
            rejected.append({"row": i, "why": str(e)})
    now = time.time()
    try:
        with db.tx() as c:
            added, same, conflicts = _store_rows(c, parsed, now)
            rejected = sorted(rejected + conflicts, key=lambda x: x["row"])
            if dry_run:
                raise _DryRun
    except _DryRun:
        pass
    return {"rows": len(parsed) + len(rejected), "added": added, "already_there": same,
            "rejected": rejected, "dry_run": dry_run}


class _DryRun(Exception):
    """Rolls the import transaction back after counting."""


def _store_rows(c, parsed: list[dict], now: float) -> tuple[int, int, list]:
    """(added, already there, rejected rows): a row that names a different clip, account or render than the
    post already has is refused, never merged."""
    added = same = 0
    conflicts = []
    for r in parsed:
        post = c.execute("SELECT id, clip_id, account_key, media_version, digest FROM learn_posts "
                         "WHERE platform=? AND post_key=?", (r["platform"], r["post_key"])).fetchone()
        if post is None:
            pid = c.execute("INSERT INTO learn_posts(platform, post_key, url, account_key, language, "
                            "clip_id, published_at, media_version, digest, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (r["platform"], r["post_key"], r["url"], r["account_key"], r["language"],
                             r["clip_id"], r["published_at"], r["media_version"], r["digest"],
                             now)).lastrowid
        else:
            clash = [k for k in ("clip_id", "account_key", "media_version", "digest")
                     if r[k] not in (None, "") and post[k] not in (None, "") and r[k] != post[k]]
            if clash:
                conflicts.append({"row": r["row"],
                                  "why": f"conflicts with this post's known {', '.join(clash)}"})
                continue
            pid = post["id"]
            # fill what was unknown, never change what is known
            c.execute("UPDATE learn_posts SET clip_id=COALESCE(clip_id, ?), published_at=COALESCE("
                      "published_at, ?), media_version=COALESCE(media_version, ?), digest=CASE digest "
                      "WHEN '' THEN ? ELSE digest END, url=CASE url WHEN '' "
                      "THEN ? ELSE url END, account_key=CASE account_key WHEN '' THEN ? ELSE account_key "
                      "END, language=CASE language WHEN '' THEN ? ELSE language END WHERE id=?",
                      (r["clip_id"], r["published_at"], r["media_version"], r["digest"], r["url"],
                       r["account_key"], r["language"], pid))
        if r.get("receipt"):                # identity only: no reading
            added += 1
            continue
        values = [r[m] for m in METRICS]
        fp = hashlib.sha1(json.dumps(values).encode()).hexdigest()[:16]
        marks = ", ".join("?" * (len(METRICS) + 6))
        cur = c.execute(f"INSERT OR IGNORE INTO learn_readings(post_id, observed_at, source, source_ref, "
                        f"{', '.join(METRICS)}, fp, imported_at) VALUES ({marks})",
                        (pid, r["observed_at"], r["source"], r["source_ref"], *values, fp, now))
        if cur.rowcount:
            added += 1
        else:
            same += 1
    return added, same, conflicts


# ---------------------------------------------------------------- post data for the reports
class PostData:
    """The store plus post_anchors / post_readings / post_proof from published deliveries and imported posts.
    Every other attribute is the store's own."""

    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        return getattr(self._store, name)

    def _posts(self) -> dict:
        return {(r["platform"], r["post_key"]): r for r in self._store.q("SELECT * FROM learn_posts")}

    def post_anchors(self) -> dict:
        return {k: v for k, v in self.timeline().items() if v["clip_id"] is not None}

    def timeline(self) -> dict:
        """Every post this app knows of, with or without a clip: published deliveries and imported posts. An
        imported post's profile label is mapped to the delivery account it matched, so one account keeps one
        sequence. A post without a known publication time also has no known creation bound (None)."""
        posts = self._posts()
        out, matched, alias = {}, set(), {}
        for d in self._store.q(
                "SELECT d.id, d.clip_id, d.language, d.provider_post_id, d.provider_url, d.public_at, "
                "d.created_at, d.media_version, t.id AS dest, t.provider, t.account "
                "FROM publish_deliveries d JOIN publish_destinations t ON t.id=d.destination_id "
                "WHERE d.status='published' AND t.provider<>'test'"):
            key = post_key(d["provider"], d["provider_post_id"] or "", d["provider_url"] or "")
            imp = posts.get((d["provider"], key))
            account = d["account"] or f"destination {d['dest']}"
            if imp:
                matched.add(imp["id"])
                if imp["account_key"]:
                    alias[(d["provider"], imp["account_key"])] = account
            at, src = (d["public_at"], "platform") if d["public_at"] else (
                (imp["published_at"], "import") if imp and imp["published_at"] else (None, "unknown"))
            out[("delivery", d["id"])] = {
                "kind": "delivery", "ref_id": d["id"], "clip_id": d["clip_id"], "platform": d["provider"],
                "account": account, "language": d["language"],
                "url": d["provider_url"], "post_id": key, "media_version": d["media_version"],
                "published_at": at, "public_bounds": (at, at) if at else None, "time_source": src,
                "created_at": d["created_at"], "learn_post": imp["id"] if imp else None}
        for p in posts.values():
            if p["id"] in matched:
                continue
            at = p["published_at"]
            out[("post", p["id"])] = {
                "kind": "post", "ref_id": p["id"], "clip_id": p["clip_id"], "platform": p["platform"],
                "account": alias.get((p["platform"], p["account_key"]),
                                     p["account_key"] or "unnamed account"),
                "language": p["language"], "url": p["url"],
                "post_id": p["post_key"], "media_version": p["media_version"], "published_at": at,
                "public_bounds": (at, at) if at else None, "time_source": "import" if at else "unknown",
                "created_at": at, "learn_post": p["id"]}
        return out

    def post_readings(self, anc: dict) -> list[dict]:
        by_post = {a["learn_post"]: a for a in anc.values() if a.get("learn_post")}
        out = []
        for r in self._store.q("SELECT * FROM learn_readings ORDER BY post_id, observed_at, id"):
            a = by_post.get(r["post_id"])
            if a is None or a["published_at"] is None:     # no age without a publication time
                continue
            if all(r[m] is None for m in METRICS if m != "duration_s"):  # no results: placement in time only
                continue
            out.append({"kind": a["kind"], "ref_id": a["ref_id"], "observed_at": r["observed_at"],
                        "age_h": (r["observed_at"] - a["published_at"]) / 3600,
                        **{m: r[m] for m in METRICS}, "source": r["source"], "label": "observation",
                        "provenance": f"imported {r['source']} reading" + (f" ({r['source_ref']})"
                                                                           if r["source_ref"] else ""),
                        "by": "import"})
        return out

    def post_proof(self, kind: str, ref: int) -> tuple[str | None, str]:
        if kind == "delivery":
            return "confirmed", "published by this app"
        if kind == "post":
            return "provisional", "imported post matched by clip id"
        return None, "not a post"

    def unmatched(self) -> list[dict]:
        """Imported posts that match no published delivery and name no clip."""
        return [{"platform": a["platform"], "post_key": a["post_id"], "url": a["url"]}
                for a in self.timeline().values() if a["clip_id"] is None]
