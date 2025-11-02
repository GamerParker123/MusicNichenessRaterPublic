from flask import Flask, redirect, abort, request, session, url_for, render_template, jsonify
import requests
import base64
import config
import math
import json
import sqlite3
from collections import Counter, defaultdict
from urllib.parse import quote
import statistics
import aiohttp
import secrets
import asyncio
from itertools import islice

def init_db():
    conn = sqlite3.connect("data.db")
    c = conn.cursor()
    
    # Existing playlists table
    c.execute("""
        CREATE TABLE IF NOT EXISTS playlists (
            id TEXT PRIMARY KEY,
            nicheness_score REAL,
            last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    # New table for shared results
    c.execute("""
        CREATE TABLE IF NOT EXISTS shared_results (
            token TEXT PRIMARY KEY,
            data TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    conn.commit()
    conn.close()

app = Flask(__name__)
app.secret_key = <secret>

# ---- Initialize DB ----
init_db()

# ---- Helpers ----

def get_token():
    code = request.args.get("code")
    if not code:
        abort(400, "Missing code from Spotify callback")

    auth_str = f"{config.CLIENT_ID}:{config.CLIENT_SECRET}"
    b64_auth = base64.b64encode(auth_str.encode()).decode()

    resp = requests.post(
        "https://accounts.spotify.com/api/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": config.REDIRECT_URI,
        },
        headers={"Authorization": f"Basic {b64_auth}"},
    )

    if resp.status_code != 200:
        print(f"Spotify token error: {resp.status_code} {resp.text}")
        abort(resp.status_code, f"Error fetching token: {resp.text}")

    token_json = resp.json()
    if "access_token" not in token_json:
        abort(500, f"Spotify did not return access_token: {token_json}")

    return token_json

def spotify_get(endpoint, token):
    resp = requests.get(
        f"https://api.spotify.com/v1/{endpoint}",
        headers={"Authorization": f"Bearer {token}"}
    )
    if resp.status_code != 200:
        print(f"Spotify API error {resp.status_code} for endpoint '{endpoint}': {resp.text}")
        return None  # explicitly return None to detect failures
    return resp.json()

# ---- Routes ----
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    auth_url = (
        "https://accounts.spotify.com/authorize"
        f"?client_id={config.CLIENT_ID}"
        f"&response_type=code"
        f"&redirect_uri={config.REDIRECT_URI}"
        f"&scope={quote(config.SCOPE)}"
    )
    return redirect(auth_url)

@app.route("/save_playlists", methods=["POST"])
def save_playlists():
    data = request.get_json()
    session["playlist_urls"] = data.get("playlist_ids", [])
    return jsonify({"status": "ok"})

@app.route("/logout")
def logout():
    session.clear()  # clears all session data, including access_token and user_logged_in
    return redirect(url_for("index"))

@app.route("/callback")
def callback():
    token_info = get_token()
    session["access_token"] = token_info["access_token"]
    session["user_logged_in"] = True

    # Set a flag to show the picker immediately on results
    session["show_picker_after_login"] = True
    return redirect(url_for("results"))

@app.route("/user_playlists")
def user_playlists():
    token = session.get("access_token")
    if not token:
        return jsonify({"error": "Not logged in"}), 401

    playlists = spotify_get("me/playlists?limit=50", token)
    if playlists is None:
        return jsonify({"error": "Failed to fetch playlists"}), 500

    # Return minimal info to the frontend
    simple_list = [
        {"id": p["id"], "name": p["name"], "image": p["images"][0]["url"] if p["images"] else None}
        for p in playlists["items"]
    ]
    return jsonify(simple_list)

# --- Helper to get artist genres ---
def get_artist_genres(artist_ids, token):
    """
    Fetch genres for a list of artist IDs from Spotify.
    Returns a dict: {artist_id: [genres]}
    """
    genres_map = {}
    for i in range(0, len(artist_ids), 50):  # Spotify allows up to 50 IDs per request
        batch = artist_ids[i:i+50]
        resp = spotify_get(f"artists?ids={','.join(batch)}", token)
        if not resp or "artists" not in resp:
            print(f"Failed to fetch genres for batch: {batch}")
            continue

        for artist in resp["artists"]:
            if artist:
                genres_map[artist["id"]] = artist.get("genres", [])
    return genres_map

def calculate_genre_diversity(tracks, all_artist_genres, genre_cap=20):
    """
    Combines:
    1. Evenness: Shannon entropy across track genres
    2. Variety: number of unique genres, capped at genre_cap
    Returns 0-100
    Variety now multiplies evenness, so low variety punishes the score.
    """
    genre_counts = Counter()

    for track in tracks:
        track_genres = set()
        for artist in track.get("artists", []):
            artist_id = artist["id"]
            track_genres.update(all_artist_genres.get(artist_id, []))
        for genre in track_genres:
            genre_counts[genre] += 1

    if not genre_counts:
        return 0.0

    # --- Evenness: Shannon entropy ---
    total_mentions = sum(genre_counts.values())
    proportions = [count / total_mentions for count in genre_counts.values()]
    entropy = -sum(p * math.log2(p) for p in proportions if p > 0)
    max_entropy = math.log2(len(genre_counts))
    evenness_score = (entropy / max_entropy) if max_entropy > 0 else 0  # normalized 0-1

    # --- Variety: capped at genre_cap ---
    variety_score = min(len(genre_counts) / genre_cap, 1.0)  # 0-1

    # --- Combine: multiply to punish low variety ---
    print("Genre evenness: ", evenness_score)
    print("Variety: ", variety_score)
    combined_score = evenness_score * variety_score * 100

    return round(combined_score, 1)

BATCH_SIZE = 50  # Spotify max batch for artist lookup

async def fetch_json(session, url, token):
    headers = {"Authorization": f"Bearer {token}"}
    async with session.get(url, headers=headers, timeout=10) as resp:
        resp.raise_for_status()
        return await resp.json()

async def fetch_artist_genres_batch(session, artist_ids, token):
    if not artist_ids:
        return {}
    url = f"https://api.spotify.com/v1/artists?ids={','.join(artist_ids)}"
    resp = await fetch_json(session, url, token)
    result = {}
    for artist in resp.get("artists", []):
        if artist:
            result[artist["id"]] = artist.get("genres", [])
    return result

async def fetch_playlist_tracks(session, playlist_id, token):
    tracks = []
    pops = []
    artist_ids = set()
    limit, offset = 100, 0

    while True:
        url = f"https://api.spotify.com/v1/playlists/{playlist_id}/tracks?limit={limit}&offset={offset}"
        resp = await fetch_json(session, url, token)
        items = resp.get("items", [])
        if not items:
            break

        for item in items:
            track = item.get("track")
            if not track or not track.get("id"):
                continue
            tracks.append(track)
            if track.get("popularity") is not None:
                pops.append(track["popularity"])
            for artist in track.get("artists", []):
                artist_ids.add(artist["id"])

        if len(items) < limit:
            break
        offset += limit

    return {
        "playlist_id": playlist_id,
        "tracks": tracks,
        "pops": pops,
        "artist_ids": artist_ids
    }

def chunked(iterable, size):
    it = iter(iterable)
    while chunk := list(islice(it, size)):
        yield chunk

@app.route("/results")
async def results():
    user_token = session.get("access_token")
    playlist_urls = session.get("playlist_urls")
    if not user_token or not playlist_urls:
        return redirect(url_for("index"))

    all_tracks = []
    all_pops = []
    playlist_scores = {}
    playlist_details = []
    seen_tracks = set()
    all_artist_genres = {}
    unique_artist_ids = set()

    async with aiohttp.ClientSession() as client_session:
        # Use `client_session` instead of `session` for aiohttp requests
        playlist_tasks = [
            fetch_playlist_tracks(client_session, extract_playlist_id(url), user_token)
            for url in playlist_urls if extract_playlist_id(url)
        ]
        results_list = await asyncio.gather(*playlist_tasks)

        # collect all unique artist IDs
        for pdata in results_list:
            unique_artist_ids.update(pdata["artist_ids"])

        # now fetch genres
        artist_tasks = [
            fetch_artist_genres_batch(client_session, batch, user_token)
            for batch in chunked(unique_artist_ids, BATCH_SIZE)
        ]
        artist_results = await asyncio.gather(*artist_tasks)
        for ar in artist_results:
            all_artist_genres.update(ar)

        # --- Process playlists ---
        for pdata in results_list:  # <- use results_list, not playlist_data
            tracks = pdata["tracks"]
            pops = pdata["pops"]
            playlist_id = pdata["playlist_id"]

            playlist_meta = await fetch_json(client_session, f"https://api.spotify.com/v1/playlists/{playlist_id}", user_token)
            playlist_info = {
                "id": playlist_id,
                "name": playlist_meta.get("name"),
                "image": playlist_meta.get("images", [{}])[0].get("url"),
                "owner": playlist_meta.get("owner", {}).get("display_name", "Unknown"),
                "tracks": len(tracks),
                "score": None
            }

            # --- Genre diversity ---
            genre_diversity = calculate_genre_diversity(tracks, all_artist_genres)

            # --- Evenness/diversity ---
            evenness, diversity_score, _ = calculate_evenness(tracks)

            # --- Average popularity ---
            avg_pop = round(sum(pops) / len(pops), 1) if pops else 0

            # --- Nicheness ---
            raw_nicheness = (100 - avg_pop) * 0.5 + diversity_score * 0.3 + genre_diversity * 0.2
            nicheness = adjust_score(raw_nicheness)

            playlist_info["score"] = nicheness
            playlist_scores[playlist_id] = nicheness
            playlist_details.append(playlist_info)

            for track in tracks:
                if track["id"] not in seen_tracks:
                    seen_tracks.add(track["id"])
                    all_tracks.append(track)
                    if track.get("popularity") is not None:
                        all_pops.append(track["popularity"])

        # --- Global metrics ---
        evenness, diversity_score, _ = calculate_evenness(all_tracks)
        avg_popularity = round(sum([t.get("popularity", 0) for t in all_tracks]) / len(all_tracks), 1) if all_tracks else 0
        global_genre_div = calculate_genre_diversity(all_tracks, all_artist_genres)
        raw_combined = (100 - avg_popularity) * 0.5 + diversity_score * 0.3 + global_genre_div * 0.2
        combined_nicheness = adjust_score(raw_combined)

        for pid in playlist_scores.keys():
            save_playlist_score(pid, combined_nicheness)

        percentile = get_percentile(combined_nicheness, exclude_ids=list(playlist_scores.keys()))
        unique_artists_count = len(unique_artist_ids)

        # --- Top Artists ---
        artist_counts = Counter()
        for track in all_tracks:
            for artist in track.get("artists", []):
                artist_counts[artist["id"]] += 1

        top_artists = []
        for artist_id, _ in artist_counts.most_common(3):
            artist_meta = await fetch_json(
                client_session,
                f"https://api.spotify.com/v1/artists/{artist_id}",
                user_token
            )
            top_artists.append({
                "name": artist_meta["name"],
                "image": artist_meta.get("images", [{}])[0].get("url")
            })

        # --- Top Genres ---
        genre_counts = Counter()
        for aid in artist_counts.keys():
            for g in all_artist_genres.get(aid, []):
                genre_counts[g] += 1

        top_genres = [g for g, _ in genre_counts.most_common(3)]

        stats = {
            "nicheness_score": combined_nicheness,
            "percentile": percentile,
            "avg_popularity": avg_popularity,
            "normalized_genre_div": round(global_genre_div, 1),
            "unique_artists": unique_artists_count,
            "top_artists": top_artists,
            "top_genres": top_genres,
            "playlists": playlist_details,
            "pops": all_pops,
            "diversity_score": diversity_score
        }

        # --- generate token & save ---
        token = secrets.token_urlsafe(6)
        conn = sqlite3.connect("data.db")
        c = conn.cursor()
        c.execute(
            "INSERT INTO shared_results (token, data) VALUES (?, ?)",
            (token, json.dumps(stats))
        )
        conn.commit()
        conn.close()

        share_url = url_for("shared_results", token=token, _external=True)

        return render_template(
            "results.html",
            share_url=share_url,  # pass to template
            **stats
        )

@app.route("/results/shared/<token>")
async def shared_results(token):
    conn = sqlite3.connect("data.db")
    c = conn.cursor()
    c.execute("SELECT data FROM shared_results WHERE token = ?", (token,))
    row = c.fetchone()
    conn.close()
    
    if not row:
        return "Invalid or expired link", 404
    
    stats = json.loads(row[0])
    
    return render_template("results.html", share_url=request.url, **stats)

def calculate_evenness(tracks, target_tracks=100):
    """
    Calculate weighted artist evenness for a list of track dicts.
    Larger playlists are rewarded; tiny playlists are scaled down.
    Returns: evenness (0–1), diversity_score (0–100), weighted_artist_counts
    """
    total_tracks = len(tracks)
    if total_tracks == 0:
        return 0, 0, {}

    # Track weights: slight boost for larger playlists
    track_weights = [1 + math.log(total_tracks + 1) / 5 for _ in tracks]
    total_weight = sum(track_weights)

    # Weighted artist counts
    weighted_artist_counts = defaultdict(float)
    for i, track in enumerate(tracks):
        artists = track.get("artists", [])
        for artist in artists:
            weighted_artist_counts[artist["id"]] += track_weights[i] / max(len(artists), 1)

    max_artists = len(weighted_artist_counts)
    if max_artists == 0:
        return 0, 0, weighted_artist_counts

    # Shannon entropy
    evenness = -sum((count / total_weight) * math.log(count / total_weight)
                     for count in weighted_artist_counts.values())

    # Normalize by log(max_artists)
    if max_artists > 1:
        evenness /= math.log(max_artists)
    evenness = min(evenness, 1.0)

    # Scale based on playlist size to prevent tiny playlists from dominating
    size_factor = min(1.0, total_tracks / target_tracks)
    evenness *= size_factor

    # Unique artist bonus (capped at 1)
    unique_bonus = min(max_artists / 50, 1)

    # Diversity score in 0–100
    diversity_score = round((evenness * 0.7 + unique_bonus * 0.3) * 100, 1)

    print("Tracks:", total_tracks)
    print("Artists:", max_artists)
    print("Evenness:", evenness)
    print("Size factor:", size_factor)
    print("Unique_bonus:", unique_bonus)

    return evenness, diversity_score, weighted_artist_counts

def adjust_score(raw_score):
    """
    Soft continuous nicheness adjustment:
    - Very mild low-end punishment
    - Gentle midrange push away from center
    - High scores gradually approach 100 only at raw ~95+
    """
    center = 50

    # Step 1: mild midrange Gaussian boost
    mid_boost = 1 + 0.05 * math.exp(-((raw_score - center)**2)/(2*20**2))
    shifted = raw_score * mid_boost

    # Step 2: very mild low-end punishment (almost linear)
    # Approaches 0 only if raw <= 5
    punishment = 1 - math.exp(- (shifted / 25) ** 3)  # cubic to reduce punishment
    punished = shifted * punishment

    # Step 3: gentle midrange push
    distance = punished - center
    push_factor = 6 * math.tanh(distance / 20)  # softer push
    amplified = punished + push_factor

    # Step 4: very mild high-end generosity
    generosity = 1 - math.exp(-(amplified - 92) / 5) if amplified > 92 else 0
    amplified += (100 - amplified) * 0.15 * generosity  # only very high raw scores reach 100

    # Step 5: clamp
    return max(0, min(100, round(amplified, 1)))

def extract_playlist_id(url):
    if "playlist/" in url:
        return url.split("playlist/")[1].split("?")[0]
    elif "spotify:playlist:" in url:
        return url.split(":")[-1]
    else:
        return None

def save_playlist_score(playlist_id, score):
    conn = sqlite3.connect("data.db")
    c = conn.cursor()
    c.execute("""
        INSERT INTO playlists (id, nicheness_score)
        VALUES (?, ?)
        ON CONFLICT(id) DO UPDATE SET
            nicheness_score=excluded.nicheness_score,
            last_updated=CURRENT_TIMESTAMP
    """, (playlist_id, float(score)))
    conn.commit()
    conn.close()

def get_percentile(score, exclude_ids=None):
    conn = sqlite3.connect("data.db")
    c = conn.cursor()

    exclude_ids = exclude_ids or []
    
    if exclude_ids:
        placeholders = ",".join("?" * len(exclude_ids))
        # Count playlists with lower score, excluding specified IDs
        c.execute(
            f"SELECT COUNT(*) FROM playlists WHERE nicheness_score < ? AND id NOT IN ({placeholders})",
            (score, *exclude_ids)
        )
        lower_count = c.fetchone()[0]

        # Total playlists, excluding specified IDs
        c.execute(
            f"SELECT COUNT(*) FROM playlists WHERE id NOT IN ({placeholders})",
            exclude_ids
        )
        total_count = c.fetchone()[0]
    else:
        c.execute("SELECT COUNT(*) FROM playlists WHERE nicheness_score <= ?", (score,))
        lower_count = c.fetchone()[0]

        c.execute("SELECT COUNT(*) FROM playlists")
        total_count = c.fetchone()[0]

    conn.close()

    if total_count == 0:
        return 0

    return round(lower_count / total_count * 100, 1)

if __name__ == "__main__":
    app.run(debug=True)
