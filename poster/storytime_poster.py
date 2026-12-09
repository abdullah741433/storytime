"""Storytime Daily Poster - a small local app that posts your videos to TikTok.

Run it with:   python storytime_poster.py
It opens http://localhost:8765 in your browser. Nothing else to install.

Put finished .mp4/.mov files in the "videos" folder next to this file.
Your keys and sign-in tokens are kept only on this computer, in
storytime_config.json and storytime_tokens.json next to this file.
"""

import html
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("STORYTIME_PORT", "8765"))
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "storytime_config.json")
TOKEN_FILE = os.path.join(HERE, "storytime_tokens.json")
VIDEO_DIR = os.path.join(HERE, "videos")

AUTH_URL = os.environ.get("TIKTOK_AUTH_URL", "https://www.tiktok.com/v2/auth/authorize/")
API = os.environ.get("TIKTOK_API", "https://open.tiktokapis.com")
DEFAULT_REDIRECT = "https://abdullah741433.github.io/storytime/callback/"
SCOPES = "user.info.basic,video.upload,video.publish"

PRIVACY_LABELS = {
    "PUBLIC_TO_EVERYONE": "Everyone",
    "MUTUAL_FOLLOW_FRIENDS": "Friends",
    "FOLLOWER_OF_CREATOR": "Followers",
    "SELF_ONLY": "Only me",
}

STATE = {"oauth_state": None}


# ---------------------------------------------------------------- storage

def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def config():
    return load_json(CONFIG_FILE)


def tokens():
    return load_json(TOKEN_FILE)


# ---------------------------------------------------------------- TikTok API

class TikTokError(Exception):
    pass


def http(method, url, data=None, headers=None, form=False):
    headers = dict(headers or {})
    body = None
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json; charset=UTF-8"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
    try:
        return json.loads(raw.decode() or "{}")
    except ValueError:
        raise TikTokError("Unexpected reply from TikTok: %r" % raw[:200])


def exchange_code(code):
    cfg = config()
    res = http("POST", API + "/v2/oauth/token/", {
        "client_key": cfg["client_key"],
        "client_secret": cfg["client_secret"],
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": cfg.get("redirect_uri") or DEFAULT_REDIRECT,
    }, form=True)
    store_tokens(res)


def store_tokens(res):
    if "access_token" not in res:
        raise TikTokError(res.get("error_description") or res.get("error") or json.dumps(res))
    res["expires_at"] = time.time() + int(res.get("expires_in", 86400)) - 60
    save_json(TOKEN_FILE, res)


def access_token():
    tok = tokens()
    if not tok:
        raise TikTokError("Not signed in.")
    if time.time() > tok.get("expires_at", 0):
        cfg = config()
        res = http("POST", API + "/v2/oauth/token/", {
            "client_key": cfg["client_key"],
            "client_secret": cfg["client_secret"],
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
        }, form=True)
        store_tokens(res)
        tok = tokens()
    return tok["access_token"]


def api(method, path, data=None):
    res = http(method, API + path, data, {"Authorization": "Bearer " + access_token()})
    err = res.get("error") or {}
    if err.get("code") not in (None, "ok"):
        raise TikTokError("%s: %s" % (err.get("code"), err.get("message")))
    return res.get("data") or {}


def user_info():
    data = api("GET", "/v2/user/info/?fields=open_id,avatar_url,display_name")
    return data.get("user", {})


def creator_info():
    return api("POST", "/v2/post/publish/creator_info/query/", {})


def chunk_plan(size):
    """TikTok wants chunks of 5-64 MB; files up to 64 MB go in one piece."""
    mb = 1024 * 1024
    if size <= 64 * mb:
        return size, 1
    chunk = 10 * mb
    return chunk, size // chunk  # the last chunk takes the remainder


def upload_file(upload_url, path):
    size = os.path.getsize(path)
    chunk, count = chunk_plan(size)
    ctype = "video/quicktime" if path.lower().endswith(".mov") else "video/mp4"
    with open(path, "rb") as f:
        for i in range(count):
            start = i * chunk
            end = size - 1 if i == count - 1 else start + chunk - 1
            f.seek(start)
            body = f.read(end - start + 1)
            req = urllib.request.Request(upload_url, data=body, method="PUT", headers={
                "Content-Type": ctype,
                "Content-Length": str(len(body)),
                "Content-Range": "bytes %d-%d/%d" % (start, end, size),
            })
            try:
                urllib.request.urlopen(req, timeout=300).read()
            except urllib.error.HTTPError as e:
                if e.code not in (200, 201, 206):
                    raise TikTokError("Upload failed (HTTP %d): %s" % (e.code, e.read()[:200]))


def start_post(path, mode, post_info):
    size = os.path.getsize(path)
    chunk, count = chunk_plan(size)
    source = {"source": "FILE_UPLOAD", "video_size": size,
              "chunk_size": chunk, "total_chunk_count": count}
    if mode == "draft":
        data = api("POST", "/v2/post/publish/inbox/video/init/", {"source_info": source})
    else:
        data = api("POST", "/v2/post/publish/video/init/",
                   {"post_info": post_info, "source_info": source})
    upload_file(data["upload_url"], path)
    return data["publish_id"]


def post_status(publish_id):
    return api("POST", "/v2/post/publish/status/fetch/", {"publish_id": publish_id})


# ---------------------------------------------------------------- pages

CSS = """
body{font-family:system-ui,Segoe UI,Arial,sans-serif;background:#f6f4fb;color:#1d1a2b;margin:0}
header{background:#2a1f4a;color:#fff;padding:16px 28px;display:flex;align-items:center;gap:12px}
header b{font-size:20px} header span{opacity:.7;font-size:14px}
main{max-width:720px;margin:28px auto;padding:0 20px}
.card{background:#fff;border-radius:14px;padding:22px 26px;margin-bottom:20px;box-shadow:0 2px 10px #0001}
h2{margin:0 0 14px;font-size:19px}
label{display:block;font-weight:600;margin:14px 0 6px}
input[type=text],input[type=password],select,textarea{width:100%;box-sizing:border-box;padding:10px;border:1px solid #ccc;border-radius:8px;font:inherit}
textarea{min-height:90px}
button,.btn{background:#fe2c55;color:#fff;border:0;border-radius:8px;padding:11px 20px;font:inherit;font-weight:600;cursor:pointer;text-decoration:none;display:inline-block}
button.secondary,.btn.secondary{background:#eee;color:#222}
button:disabled{background:#bbb;cursor:not-allowed}
.acct{display:flex;align-items:center;gap:14px}
.acct img{width:56px;height:56px;border-radius:50%;object-fit:cover;background:#ddd}
.muted{color:#666;font-size:14px}
.err{background:#fde8ec;color:#8a1030;padding:12px 16px;border-radius:8px;margin-bottom:16px}
.ok{background:#e6f7ee;color:#11603a;padding:12px 16px;border-radius:8px}
.row{display:flex;gap:18px;flex-wrap:wrap}
.row label{font-weight:400;display:flex;align-items:center;gap:6px;margin:6px 0}
.sub{margin-left:26px}
.hidden{display:none}
"""


def page(body, title="Storytime Daily Poster"):
    return ("<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
            "<title>%s</title><style>%s</style></head><body>"
            "<header><b>Storytime Daily Poster</b><span>posts to your own TikTok account</span></header>"
            "<main>%s</main></body></html>") % (html.escape(title), CSS, body)


def e(s):
    return html.escape(str(s if s is not None else ""), quote=True)


def error_box(msg):
    return "<div class='err'>%s</div>" % e(msg) if msg else ""


def setup_page(msg=""):
    cfg = config() or {}
    return page(error_box(msg) + """
<div class='card'><h2>Connect your TikTok app</h2>
<p class='muted'>Copy these from your app in the TikTok developer portal
(use the <b>Sandbox</b> keys while testing). They stay on this computer.</p>
<form method='post' action='/setup'>
<label>Client key</label><input type='text' name='client_key' value='%s' required>
<label>Client secret</label><input type='password' name='client_secret' required>
<label>Redirect URI</label><input type='text' name='redirect_uri' value='%s' required>
<p><button>Save</button></p></form></div>""" % (
        e(cfg.get("client_key", "")), e(cfg.get("redirect_uri") or DEFAULT_REDIRECT)))


def login_page(msg=""):
    cfg = config()
    STATE["oauth_state"] = secrets.token_urlsafe(16)
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_key": cfg["client_key"],
        "scope": SCOPES,
        "response_type": "code",
        "redirect_uri": cfg.get("redirect_uri") or DEFAULT_REDIRECT,
        "state": STATE["oauth_state"],
    })
    return page(error_box(msg) + """
<div class='card'><h2>Step 1 &middot; Log in with TikTok</h2>
<p>Storytime will ask TikTok for permission to read your basic profile
(name and avatar) and to upload and post videos to your account.</p>
<p><a class='btn' href='%s' target='_blank' rel='noopener'>Log in with TikTok</a></p></div>
<div class='card'><h2>Step 2 &middot; Paste the authorization code</h2>
<p class='muted'>After you approve, TikTok sends you to the Storytime page, which shows a code.
Paste that code (or the whole address of that page) here.</p>
<form method='post' action='/code'>
<input type='text' name='code' required placeholder='Authorization code'>
<p><button>Connect account</button></p></form></div>
<p class='muted'><a href='/setup'>Change app keys</a></p>""" % e(url))


def list_videos():
    os.makedirs(VIDEO_DIR, exist_ok=True)
    return sorted(f for f in os.listdir(VIDEO_DIR)
                  if f.lower().endswith((".mp4", ".mov")))


def home_page(msg=""):
    try:
        user = user_info()
        creator = creator_info()
    except TikTokError as ex:
        return login_page("Please log in again (%s)" % ex)

    vids = list_videos()
    vid_opts = "".join("<option value='%s'>%s</option>" % (e(v), e(v)) for v in vids)
    if not vids:
        vid_opts = "<option value=''>No videos yet - put .mp4 files in the videos folder</option>"

    privacy_opts = "<option value='' selected disabled>Choose who can see this post</option>" + "".join(
        "<option value='%s'>%s</option>" % (e(p), e(PRIVACY_LABELS.get(p, p)))
        for p in creator.get("privacy_level_options", []))

    def toggle(name, label, disabled):
        if disabled:
            return ("<label><input type='checkbox' disabled> %s "
                    "<span class='muted'>(turned off in your TikTok settings)</span></label>") % label
        return "<label><input type='checkbox' name='%s'> %s</label>" % (name, label)

    can_post = creator.get("can_post", True) is not False
    max_sec = creator.get("max_video_post_duration_sec")

    return page(error_box(msg) + """
<div class='card acct'><img src='%(avatar)s' alt=''>
<div><div class='muted'>Connected TikTok account</div><b>%(name)s</b></div>
<div style='margin-left:auto'><a class='btn secondary' href='/logout'>Disconnect</a></div></div>

<div class='card'><h2>Post a story video</h2>
<form method='post' action='/post' id='f'>
<label>Video</label><select name='video' required>%(vids)s</select>
<p class='muted'>Max length for your account: %(max)s seconds.</p>

<label>How to send it</label>
<div class='row'>
<label><input type='radio' name='mode' value='draft' checked> Send to my TikTok inbox as a draft
<span class='muted'>(finish and post it in the TikTok app)</span></label>
<label><input type='radio' name='mode' value='direct'> Post directly to %(nick)s</label></div>

<div id='direct' class='hidden'>
<label>Caption</label><textarea name='title' maxlength='2200'></textarea>
<label>Who can view this video</label><select name='privacy' id='privacy'>%(privacy)s</select>
<label>Allow users to</label>
<div class='row'>%(comment)s %(duet)s %(stitch)s</div>
<label>Disclose video content</label>
<div class='row'><label><input type='checkbox' name='commercial' id='commercial'>
This video promotes goods or services</label></div>
<div id='commercial_opts' class='sub hidden'>
<div class='row'><label><input type='checkbox' name='brand_organic' id='bo'> Your brand</label>
<label><input type='checkbox' name='brand_content' id='bc'> Branded content</label></div>
<p class='muted' id='commercial_note'></p></div>
<p class='muted' id='consent'>By posting, you agree to TikTok's
<a href='https://www.tiktok.com/legal/page/global/music-usage-confirmation/en' target='_blank'>Music Usage Confirmation</a>.</p>
</div>
<p><button id='go' %(dis)s>Send to TikTok</button></p>
%(cant)s
</form></div>
<script>
const f=document.getElementById('f'),dir=document.getElementById('direct'),pv=document.getElementById('privacy'),
 com=document.getElementById('commercial'),co=document.getElementById('commercial_opts'),bo=document.getElementById('bo'),
 bc=document.getElementById('bc'),note=document.getElementById('commercial_note'),consent=document.getElementById('consent'),go=document.getElementById('go');
function upd(){
 const direct=f.mode.value==='direct'; dir.classList.toggle('hidden',!direct);
 co.classList.toggle('hidden',!com.checked);
 const selfOnly=pv.value==='SELF_ONLY';
 for(const o of pv.options){ if(o.value==='SELF_ONLY'){o.disabled=bc.checked;} }
 if(bc.checked&&selfOnly){pv.value='';}
 note.textContent=bc.checked?'Your photo/video will be labeled as \\'Paid partnership\\'. Branded content can\\'t be private.':
   (bo.checked?'Your photo/video will be labeled as \\'Promotional content\\'.':'');
 consent.innerHTML=bc.checked?"By posting, you agree to TikTok's <a href='https://www.tiktok.com/legal/page/global/bc-policy/en' target='_blank'>Branded Content Policy</a> and <a href='https://www.tiktok.com/legal/page/global/music-usage-confirmation/en' target='_blank'>Music Usage Confirmation</a>.":
   "By posting, you agree to TikTok's <a href='https://www.tiktok.com/legal/page/global/music-usage-confirmation/en' target='_blank'>Music Usage Confirmation</a>.";
 let ok=true; if(direct){ if(!pv.value) ok=false; if(com.checked&&!bo.checked&&!bc.checked) ok=false; }
 go.disabled=!ok||%(dis_js)s;
}
f.addEventListener('change',upd); upd();
</script>""" % {
        "avatar": e(user.get("avatar_url", "")),
        "name": e(user.get("display_name", "")),
        "nick": e(creator.get("creator_nickname") or user.get("display_name", "your account")),
        "vids": vid_opts,
        "max": e(max_sec if max_sec else "?"),
        "privacy": privacy_opts,
        "comment": toggle("allow_comment", "Comment", creator.get("comment_disabled")),
        "duet": toggle("allow_duet", "Duet", creator.get("duet_disabled")),
        "stitch": toggle("allow_stitch", "Stitch", creator.get("stitch_disabled")),
        "dis": "" if (vids and can_post) else "disabled",
        "dis_js": "false" if (vids and can_post) else "true",
        "cant": "" if can_post else "<p class='err'>TikTok says this account can't post right now. Please try again later.</p>",
    })


def status_page(publish_id, mode):
    what = "draft in your TikTok inbox" if mode == "draft" else "post"
    return page("""
<div class='card'><h2>Sending your video to TikTok</h2>
<p id='s'>Uploaded. Waiting for TikTok to process your %s...</p>
<p class='muted'>Publish ID: %s</p>
<p><a class='btn secondary' href='/'>Back</a></p></div>
<script>
async function poll(){
 const r=await fetch('/status?id=%s'); const d=await r.json(); const s=document.getElementById('s');
 if(d.error){s.className='err';s.textContent=d.error;return;}
 const st=d.status||'';
 if(st==='SEND_TO_USER_INBOX'){s.className='ok';s.textContent='Done! Open TikTok and check your inbox notifications to finish and post the draft.';return;}
 if(st==='PUBLISH_COMPLETE'){s.className='ok';s.textContent='Posted! It may take a few minutes to appear on your profile.';return;}
 if(st==='FAILED'){s.className='err';s.textContent='TikTok could not post it: '+(d.fail_reason||'unknown reason');return;}
 s.textContent='TikTok status: '+st+' ...'; setTimeout(poll,3000);
}
poll();
</script>""" % (what, e(publish_id), urllib.parse.quote(publish_id)))


# ---------------------------------------------------------------- server

def extract_code(text):
    text = text.strip()
    if "code=" in text:
        q = urllib.parse.urlsplit(text).query or text.split("?", 1)[-1]
        vals = urllib.parse.parse_qs(q).get("code")
        if vals:
            return vals[0]
    return text


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, status=200, ctype="text/html; charset=utf-8"):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to):
        self.send_response(303)
        self.send_header("Location", to)
        self.end_headers()

    def form(self):
        n = int(self.headers.get("Content-Length") or 0)
        q = urllib.parse.parse_qs(self.rfile.read(n).decode(), keep_blank_values=True)
        return {k: v[0] for k, v in q.items()}

    def local_only(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("localhost", "127.0.0.1")

    def do_GET(self):
        if not self.local_only():
            return self.send("Forbidden", 403, "text/plain")
        url = urllib.parse.urlsplit(self.path)
        try:
            if url.path == "/setup":
                return self.send(setup_page())
            if url.path == "/logout":
                if os.path.exists(TOKEN_FILE):
                    os.remove(TOKEN_FILE)
                return self.redirect("/")
            if url.path == "/status":
                pid = urllib.parse.parse_qs(url.query).get("id", [""])[0]
                try:
                    d = post_status(pid)
                except TikTokError as ex:
                    d = {"error": str(ex)}
                return self.send(json.dumps(d), ctype="application/json")
            if url.path != "/":
                return self.send("Not found", 404, "text/plain")
            if not config():
                return self.send(setup_page())
            if not tokens():
                return self.send(login_page())
            return self.send(home_page())
        except Exception as ex:  # show problems instead of a blank page
            return self.send(page(error_box("Something went wrong: %s" % ex)), 500)

    def do_POST(self):
        if not self.local_only() or self.headers.get("Origin") not in (
                None, "http://localhost:%d" % PORT, "http://127.0.0.1:%d" % PORT):
            return self.send("Forbidden", 403, "text/plain")
        url = urllib.parse.urlsplit(self.path)
        f = self.form()
        try:
            if url.path == "/setup":
                save_json(CONFIG_FILE, {
                    "client_key": f.get("client_key", "").strip(),
                    "client_secret": f.get("client_secret", "").strip(),
                    "redirect_uri": f.get("redirect_uri", "").strip() or DEFAULT_REDIRECT,
                })
                return self.redirect("/")
            if url.path == "/code":
                try:
                    exchange_code(extract_code(f.get("code", "")))
                except TikTokError as ex:
                    return self.send(login_page("TikTok didn't accept that code: %s" % ex))
                return self.redirect("/")
            if url.path == "/post":
                name = os.path.basename(f.get("video", ""))
                path = os.path.join(VIDEO_DIR, name)
                if not name or not os.path.isfile(path):
                    return self.send(home_page("Pick a video from the list."))
                mode = "direct" if f.get("mode") == "direct" else "draft"
                info = None
                if mode == "direct":
                    if not f.get("privacy"):
                        return self.send(home_page("Choose who can view the video."))
                    info = {
                        "title": f.get("title", ""),
                        "privacy_level": f["privacy"],
                        "disable_comment": "allow_comment" not in f,
                        "disable_duet": "allow_duet" not in f,
                        "disable_stitch": "allow_stitch" not in f,
                        "brand_content_toggle": "brand_content" in f,
                        "brand_organic_toggle": "brand_organic" in f,
                    }
                try:
                    pid = start_post(path, mode, info)
                except TikTokError as ex:
                    return self.send(home_page("TikTok refused the upload: %s" % ex))
                return self.send(status_page(pid, mode))
            return self.send("Not found", 404, "text/plain")
        except Exception as ex:
            return self.send(page(error_box("Something went wrong: %s" % ex)), 500)


def main():
    os.makedirs(VIDEO_DIR, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = "http://localhost:%d/" % PORT
    print("Storytime Daily Poster is running at", url)
    print("Leave this window open while you use it. Press Ctrl+C to stop.")
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
