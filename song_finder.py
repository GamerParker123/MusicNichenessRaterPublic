import requests
from urllib.parse import urlencode
from flask import Flask, request
import webbrowser
import config

CLIENT_ID = config.CLIENT_ID
CLIENT_SECRET = config.CLIENT_SECRET
REDIRECT_URI = "http://127.0.0.1:5000/callback"
SCOPES = "playlist-modify-private playlist-modify-public"

app = Flask(__name__)
access_token = None

# --- Step 1: Start OAuth flow ---
def start_oauth():
    auth_url = "https://accounts.spotify.com/authorize?" + urlencode({
        "client_id": CLIENT_ID,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES
    })
    print("Opening browser for Spotify authorization...")
    webbrowser.open(auth_url)

# --- Step 2: Flask route to catch redirect ---
@app.route("/callback")
def callback():
    global access_token
    code = request.args.get("code")
    if not code:
        return "Authorization failed. No code received."

    # Exchange code for access token
    token_url = "https://accounts.spotify.com/api/token"
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET
    }
    resp = requests.post(token_url, data=data)
    resp.raise_for_status()
    access_token = resp.json()["access_token"]
    return "Authorization successful! You can close this browser window."

# --- Step 3: Fetch low-pop tracks ---
def fetch_low_pop_tracks(token, genre, max_popularity=10, total_limit=200):
    url = "https://api.spotify.com/v1/search"
    headers = {"Authorization": f"Bearer {token}"}
    all_tracks = []

    for offset in range(0, total_limit, 50):  # 50 per page
        params = {
            "q": f'genre:"{genre}"',
            "type": "track",
            "limit": 50,
            "offset": offset
        }
        response = requests.get(url, headers=headers, params=params)
        response.raise_for_status()
        items = response.json().get("tracks", {}).get("items", [])
        if not items:
            break
        filtered = [t for t in items if t.get("popularity", 0) <= max_popularity]
        all_tracks.extend(filtered)
        print(f"Fetched {len(filtered)} low-pop tracks (offset {offset})")

    print(f"Total fetched: {len(all_tracks)} low-pop tracks for genre '{genre}'")
    return all_tracks

# --- Step 4: Get user ID ---
def get_user_id(token):
    url = "https://api.spotify.com/v1/me"
    headers = {"Authorization": f"Bearer {token}"}
    response = requests.get(url, headers=headers)
    response.raise_for_status()
    return response.json()["id"]

# --- Step 5: Create playlist ---
def create_playlist(token, user_id, name="Low-Pop Tracks"):
    url = f"https://api.spotify.com/v1/users/{user_id}/playlists"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    data = {"name": name, "description": "Automatically generated low-pop tracks playlist", "public": False}
    response = requests.post(url, headers=headers, json=data)
    response.raise_for_status()
    return response.json()["id"]

# --- Step 6: Add tracks ---
def add_tracks_to_playlist(token, playlist_id, track_ids):
    url = f"https://api.spotify.com/v1/playlists/{playlist_id}/tracks"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    for i in range(0, len(track_ids), 100):
        batch = track_ids[i:i+100]
        data = {"uris": [f"spotify:track:{tid}" for tid in batch]}
        response = requests.post(url, headers=headers, json=data)
        response.raise_for_status()
        print(f"Added {len(batch)} tracks to playlist.")

# --- Main execution ---
if __name__ == "__main__":
    start_oauth()
    # Run Flask server (blocks here until redirect hits /callback)
    app.run(port=5000)

    if access_token:
        user_id = get_user_id(access_token)
        playlist_id = create_playlist(access_token, user_id)
        tracks = fetch_low_pop_tracks(access_token, genre="ambient", max_popularity=10)
        track_ids = [t["id"] for t in tracks]
        add_tracks_to_playlist(access_token, playlist_id, track_ids)
        for t in tracks:
            print(f'{t["name"]} - {t["artists"][0]["name"]} (Pop: {t["popularity"]})')
