"""Persman: homepage posts — text, image, video announcements.

Admins manage posts at /admin/posts. Published posts show on the homepage
(rendered by public_home.html via the home() route in app.py).

Storage:
  data/sites/<slug>/posts/<id>.<ext>       (images)
  data/sites/<slug>/posts/<id>.video.<ext> (videos)

Video can also be a YouTube/Vimeo URL stored in video_url.
"""
import os
import re
import secrets
import sqlite3
import warnings
from io import BytesIO
from pathlib import Path

from flask import (abort, flash, g, redirect, render_template, request,
                   send_from_directory, url_for)
from werkzeug.utils import secure_filename

from app import DATA, DB_PATH, admin_required, app, audit, commit_github, get_db, iso, now
from sites import scoped, _is_holding_admin

try:
    from PIL import Image, ImageOps
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_VIDEO_BYTES = 50 * 1024 * 1024
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}
VIDEO_EXTS = {"mp4", "webm", "mov"}
POSTS_ROOT = DATA / "sites"

YT_RE = re.compile(r"(?:youtube\.com/watch\?v=|youtu\.be/)([\w-]{11})")
VIMEO_RE = re.compile(r"vimeo\.com/(\d+)")


# ---- schema bootstrap ---------------------------------------------------
def _init_posts_db():
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS homepage_posts (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          title TEXT NOT NULL,
          body TEXT NOT NULL DEFAULT '',
          image_ext TEXT,
          video_url TEXT,
          video_ext TEXT,
          published INTEGER NOT NULL DEFAULT 1,
          position INTEGER NOT NULL DEFAULT 0,
          site_slug TEXT NOT NULL DEFAULT 'holding',
          created_at TEXT NOT NULL,
          created_by TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_posts_site ON homepage_posts(site_slug, published, position);
    """)
    con.commit()
    con.close()


_init_posts_db()


# ---- helpers ------------------------------------------------------------
def _posts_dir(site_slug):
    folder = POSTS_ROOT / site_slug / "posts"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _sniff_image(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _process_image(data):
    kind = _sniff_image(data)
    if kind not in IMAGE_EXTS:
        raise ValueError("is not a JPG, PNG or WebP image")
    if not HAVE_PIL:
        return data, kind
    Image.MAX_IMAGE_PIXELS = 60_000_000
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            im = Image.open(BytesIO(data))
            im.load()
            im = ImageOps.exif_transpose(im)
    except Exception:
        raise ValueError("could not be read as an image")
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        flat = Image.new("RGB", im.size, (255, 255, 255))
        flat.paste(im, mask=im.getchannel("A"))
        im = flat
    im = im.convert("RGB")
    im.thumbnail((1600, 1600))
    out = BytesIO()
    im.save(out, "JPEG", quality=85, optimize=True)
    return out.getvalue(), "jpg"


def _detect_video_ext(filename, data):
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if data[4:8] == b"ftyp":
        return "mp4"
    ext = (filename or "").rsplit(".", 1)[-1].lower()
    if ext in VIDEO_EXTS:
        return ext
    return None


# ---- admin routes -------------------------------------------------------
@app.route("/admin/posts")
@admin_required
def admin_posts():
    db = get_db()
    if _is_holding_admin(g.user):
        rows = db.execute(
            "SELECT * FROM homepage_posts ORDER BY position, id DESC").fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM homepage_posts WHERE site_slug=? ORDER BY position, id DESC",
            (g.site_slug,)).fetchall()
    return render_template("admin_posts.html", posts=rows)


@app.route("/admin/posts/new", methods=["GET", "POST"])
@admin_required
def admin_post_new():
    if request.method == "POST":
        return _save_post(None)
    return render_template("admin_post_form.html", post=None, is_new=True)


@app.route("/admin/posts/<int:pid>/edit", methods=["GET", "POST"])
@admin_required
def admin_post_edit(pid):
    db = get_db()
    _sql, _args = scoped("SELECT * FROM homepage_posts WHERE id=?", pid)
    post = db.execute(_sql, _args).fetchone()
    if post is None:
        abort(404)
    if request.method == "POST":
        return _save_post(post)
    return render_template("admin_post_form.html", post=post, is_new=False)


def _save_post(existing):
    db = get_db()
    title = request.form.get("title", "").strip()[:200]
    body = request.form.get("body", "").strip()[:5000]
    published = 1 if request.form.get("published") == "1" else 0
    video_url = request.form.get("video_url", "").strip()[:300]

    if not title:
        flash("Title is required.", "error")
        return redirect(request.url)

    target_site = existing["site_slug"] if existing else g.site_slug

    # Read file uploads into memory first
    image_file = request.files.get("image")
    image_bytes = None
    new_image_ext = None
    if image_file and image_file.filename:
        data = image_file.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            flash("Image is larger than 5 MB.", "error")
            return redirect(request.url)
        try:
            image_bytes, new_image_ext = _process_image(data)
        except ValueError as e:
            flash(f"Image {e}.", "error")
            return redirect(request.url)

    video_file = request.files.get("video")
    video_bytes = None
    new_video_ext = None
    if video_file and video_file.filename:
        data = video_file.read(MAX_VIDEO_BYTES + 1)
        if len(data) > MAX_VIDEO_BYTES:
            flash("Video is larger than 50 MB.", "error")
            return redirect(request.url)
        ext = _detect_video_ext(video_file.filename, data)
        if not ext:
            flash("Video must be MP4, WebM or MOV.", "error")
            return redirect(request.url)
        video_bytes = data
        new_video_ext = ext

    image_ext = new_image_ext if new_image_ext else (existing["image_ext"] if existing else None)
    video_ext = new_video_ext if new_video_ext else (existing["video_ext"] if existing else None)
    t = iso(now())

    if existing:
        db.execute(
            "UPDATE homepage_posts SET title=?, body=?, image_ext=?, video_url=?, "
            "video_ext=?, published=?, updated_at=? WHERE id=?",
            (title, body, image_ext, video_url or None, video_ext, published, t, existing["id"]))
        pid = existing["id"]
        audit(g.user["id"], "post_edited", str(pid), title)
    else:
        cur = db.execute(
            "INSERT INTO homepage_posts (title, body, image_ext, video_url, video_ext, "
            "published, position, site_slug, created_at, created_by, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (title, body, image_ext, video_url or None, video_ext, published, 0,
             target_site, t, g.user["id"], t))
        pid = cur.lastrowid
        audit(g.user["id"], "post_created", str(pid), title)
    db.commit()

    # Save files
    folder = _posts_dir(target_site)
    if image_bytes and new_image_ext:
        (folder / f"{pid}.{new_image_ext}").write_bytes(image_bytes)
    if video_bytes and new_video_ext:
        (folder / f"{pid}.video.{new_video_ext}").write_bytes(video_bytes)

    commit_github(f"Post: {title[:60]}")
    flash("Post saved.", "ok")
    return redirect(url_for("admin_posts"))


@app.route("/admin/posts/<int:pid>/delete", methods=["POST"])
@admin_required
def admin_post_delete(pid):
    db = get_db()
    _sql, _args = scoped("SELECT * FROM homepage_posts WHERE id=?", pid)
    post = db.execute(_sql, _args).fetchone()
    if post is None:
        abort(404)
    folder = _posts_dir(post["site_slug"])
    if post["image_ext"]:
        (folder / f"{pid}.{post['image_ext']}").unlink(missing_ok=True)
    if post["video_ext"]:
        (folder / f"{pid}.video.{post['video_ext']}").unlink(missing_ok=True)
    db.execute("DELETE FROM homepage_posts WHERE id=?", (pid,))
    audit(g.user["id"], "post_deleted", str(pid), post["title"])
    db.commit()
    commit_github(f"Post deleted: {pid}")
    flash("Post deleted.", "ok")
    return redirect(url_for("admin_posts"))


@app.route("/posts/<int:pid>/image")
def post_image(pid):
    db = get_db()
    row = db.execute("SELECT * FROM homepage_posts WHERE id=?", (pid,)).fetchone()
    if row is None or not row["image_ext"]:
        abort(404)
    folder = _posts_dir(row["site_slug"])
    return send_from_directory(folder, f"{pid}.{row['image_ext']}",
                               max_age=3600, mimetype=f"image/{row['image_ext']}")


@app.route("/posts/<int:pid>/video")
def post_video(pid):
    db = get_db()
    row = db.execute("SELECT * FROM homepage_posts WHERE id=?", (pid,)).fetchone()
    if row is None or not row["video_ext"]:
        abort(404)
    folder = _posts_dir(row["site_slug"])
    return send_from_directory(folder, f"{pid}.video.{row['video_ext']}",
                               max_age=3600, mimetype=f"video/{row['video_ext']}")


# ---- helper for the home() route ----------------------------------------
def get_homepage_posts(limit=6):
    """Published posts for the current site's homepage."""
    db = get_db()
    rows = db.execute(
        "SELECT * FROM homepage_posts WHERE site_slug=? AND published=1 "
        "ORDER BY position, id DESC LIMIT ?",
        (g.site_slug, limit)).fetchall()
    result = []
    for r in rows:
        item = dict(r)
        item["image_url"] = url_for("post_image", pid=r["id"]) if r["image_ext"] else None
        item["video_file_url"] = url_for("post_video", pid=r["id"]) if r["video_ext"] else None
        if r["video_url"]:
            yt = YT_RE.search(r["video_url"])
            if yt:
                item["video_embed_url"] = f"https://www.youtube.com/embed/{yt.group(1)}"
                item["video_type"] = "youtube"
            else:
                vm = VIMEO_RE.search(r["video_url"])
                if vm:
                    item["video_embed_url"] = f"https://player.vimeo.com/video/{vm.group(1)}"
                    item["video_type"] = "vimeo"
                else:
                    item["video_embed_url"] = r["video_url"]
                    item["video_type"] = "external"
        result.append(item)
    return result