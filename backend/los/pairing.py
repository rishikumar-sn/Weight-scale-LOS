import base64
import hmac
import os
from urllib.parse import unquote, urlsplit

from cryptography.fernet import Fernet


def cipher():
    secret = os.getenv("LOS_PAIRING_SECRET") or os.getenv("LOS_DB_PASSWORD")
    if not secret:
        password = urlsplit(os.environ["LOS_DATABASE_URL"]).password
        secret = unquote(password) if password else ""
    if not secret:
        raise ValueError("Configure LOS_PAIRING_SECRET to store station pairing credentials.")
    key = hmac.digest(secret.encode(), b"EMBSYS LOS station pairing", "sha256")
    return Fernet(base64.urlsafe_b64encode(key))


def pairing_url(url):
    url = url.rstrip("/")
    endpoint = urlsplit(url)
    if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username
            or endpoint.password or endpoint.query or endpoint.fragment
            or endpoint.path not in {"", "/api/v1"} or any(char.isspace() for char in url)
            or endpoint.port == 0):
        raise ValueError("Enter the HTTP or HTTPS LOS address reachable by the machine.")
    return url
