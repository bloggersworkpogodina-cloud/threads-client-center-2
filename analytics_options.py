def tracks_telegram(client):
    return bool(client and "track_telegram" in client.keys() and client["track_telegram"])
