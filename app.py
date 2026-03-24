import csv
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from io import StringIO
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from flask import Flask, Response, jsonify, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException

from integrations.oauth.hubspot import get_auth_url, get_tokens
from integrations.scheduler import add_interval_job, start as start_scheduler

required = ["POLAR_PRODUCT_ID", "APP_SECRET_KEY"]
missing = [v for v in required if not os.environ.get(v)]
if missing:
    raise RuntimeError(f"Missing env vars: {missing}")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "app.db")
DEFAULT_USER_ID = "default"
HUBSPOT_CLIENT_ID = os.environ.get("HUBSPOT_CLIENT_ID", "").strip()
HUBSPOT_CLIENT_SECRET = os.environ.get("HUBSPOT_CLIENT_SECRET", "").strip()
POLAR_PRODUCT_ID = os.environ["POLAR_PRODUCT_ID"].strip()
HUBSPOT_TOKEN_URL = "https://api.hubapi.com/oauth/v1/token"
HUBSPOT_PROPERTIES_URL = "https://api.hubapi.com/crm/v3/properties/contacts"
HUBSPOT_CONTACTS_URL = "https://api.hubapi.com/crm/v3/objects/contacts"
DEFAULT_SELECTED_PROPERTIES = ["email", "firstname", "lastname", "company", "jobtitle"]
REQUIRED_PROPERTIES = ["email"]
PROPERTY_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

app = Flask(__name__)
app.secret_key = os.environ["APP_SECRET_KEY"]
app.config["JSON_SORT_KEYS"] = False


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = db_connection()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS hubspot_connections (
            user_id TEXT PRIMARY KEY,
            access_token TEXT NOT NULL,
            refresh_token TEXT NOT NULL,
            expires_at INTEGER,
            portal_id TEXT NOT NULL DEFAULT '',
            connected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS export_configs (
            user_id TEXT PRIMARY KEY,
            sheet_name TEXT NOT NULL,
            selected_properties TEXT NOT NULL,
            export_key TEXT NOT NULL,
            contact_count INTEGER NOT NULL DEFAULT 0,
            last_synced_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS property_cache (
            user_id TEXT PRIMARY KEY,
            properties_json TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS sync_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            status TEXT NOT NULL,
            rows_exported INTEGER NOT NULL DEFAULT 0,
            message TEXT NOT NULL DEFAULT '',
            preview_json TEXT NOT NULL DEFAULT '[]',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    conn.commit()
    conn.close()


init_db()


def ensure_background_sync_job() -> None:
    try:
        start_scheduler()
        add_interval_job(sync_all_exports, minutes=15, job_id="hubspot_google_sheets_sync")
        app.logger.info("Background sync scheduler started")
    except Exception as exc:
        log_error("Failed to initialize background sync scheduler", exc)


def log_request() -> None:
    app.logger.info(
        "request method=%s path=%s remote=%s",
        request.method,
        request.path,
        request.headers.get("X-Forwarded-For", request.remote_addr),
    )


def log_error(message: str, exc: Exception | None = None) -> None:
    if exc is not None:
        app.logger.error("%s: %s", message, exc, exc_info=True)
    else:
        app.logger.error("%s", message)


def is_api_path(path: str | None) -> bool:
    return path in {"/health", "/submit", "/connect", "/callback", "/sync", "/pay"}


def json_error(message: str, status_code: int = 400, **extra: Any):
    payload = {"error": message, **extra}
    response = jsonify(payload)
    response.status_code = status_code
    return response


def get_user_id() -> str:
    return DEFAULT_USER_ID


def load_connection(user_id: str) -> dict[str, Any] | None:
    conn = db_connection()
    row = conn.execute(
        "SELECT * FROM hubspot_connections WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def save_connection_tokens(
    user_id: str,
    access_token: str,
    refresh_token: str,
    expires_in: int | None,
    portal_id: str = "",
) -> None:
    expires_at = int(time.time()) + int(expires_in) if expires_in else None
    conn = db_connection()
    conn.execute(
        """
        INSERT INTO hubspot_connections (
            user_id, access_token, refresh_token, expires_at, portal_id, connected_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id) DO UPDATE SET
            access_token = excluded.access_token,
            refresh_token = excluded.refresh_token,
            expires_at = excluded.expires_at,
            portal_id = excluded.portal_id,
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, access_token, refresh_token, expires_at, portal_id),
    )
    conn.commit()
    conn.close()


def load_export_config(user_id: str) -> dict[str, Any] | None:
    conn = db_connection()
    row = conn.execute(
        "SELECT * FROM export_configs WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def save_export_config(user_id: str, sheet_name: str, selected_properties: list[str]) -> dict[str, Any]:
    current = load_export_config(user_id)
    export_key = current["export_key"] if current else secrets.token_urlsafe(24)
    conn = db_connection()
    conn.execute(
        """
        INSERT INTO export_configs (
            user_id, sheet_name, selected_properties, export_key, contact_count, last_synced_at,
            created_at, updated_at
        )
        VALUES (?, ?, ?, ?, 0, NULL, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id) DO UPDATE SET
            sheet_name = excluded.sheet_name,
            selected_properties = excluded.selected_properties,
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, sheet_name, json.dumps(selected_properties), export_key),
    )
    conn.commit()
    conn.close()
    return load_export_config(user_id) or {}


def save_property_cache(user_id: str, properties: list[dict[str, Any]]) -> None:
    conn = db_connection()
    conn.execute(
        """
        INSERT INTO property_cache (user_id, properties_json, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id) DO UPDATE SET
            properties_json = excluded.properties_json,
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, json.dumps(properties)),
    )
    conn.commit()
    conn.close()


def load_property_cache(user_id: str) -> list[dict[str, Any]]:
    conn = db_connection()
    row = conn.execute(
        "SELECT properties_json FROM property_cache WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    conn.close()
    if not row:
        return []
    try:
        return json.loads(row["properties_json"])
    except Exception as exc:
        log_error("Failed to parse property cache", exc)
        return []


def record_sync_run(user_id: str, status: str, rows_exported: int, message: str, preview: list[dict[str, Any]]) -> None:
    conn = db_connection()
    conn.execute(
        """
        INSERT INTO sync_runs (user_id, status, rows_exported, message, preview_json, created_at)
        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (user_id, status, rows_exported, message, json.dumps(preview)),
    )
    conn.commit()
    conn.close()


def fetch_recent_runs(user_id: str, limit: int = 5) -> list[dict[str, Any]]:
    conn = db_connection()
    rows = conn.execute(
        """
        SELECT * FROM sync_runs
        WHERE user_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (user_id, limit),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def list_export_user_ids() -> list[str]:
    conn = db_connection()
    rows = conn.execute("SELECT user_id FROM export_configs ORDER BY updated_at DESC").fetchall()
    conn.close()
    return [str(row["user_id"]) for row in rows if row and row["user_id"]]


def update_export_metadata(user_id: str, rows_exported: int) -> None:
    conn = db_connection()
    conn.execute(
        """
        UPDATE export_configs
        SET contact_count = ?, last_synced_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ?
        """,
        (rows_exported, user_id),
    )
    conn.commit()
    conn.close()


def normalize_properties(raw_properties: list[dict[str, Any]]) -> list[dict[str, Any]]:
    catalog: list[dict[str, Any]] = []
    seen: set[str] = set()
    for prop in raw_properties:
        name = str(prop.get("name", "")).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        catalog.append(
            {
                "name": name,
                "label": str(prop.get("label") or name).strip(),
                "description": str(prop.get("description") or "").strip(),
                "groupName": str(prop.get("groupName") or "").strip(),
                "type": str(prop.get("type") or "").strip(),
            }
        )

    default_order = {name: index for index, name in enumerate(DEFAULT_SELECTED_PROPERTIES)}
    catalog.sort(key=lambda item: (default_order.get(item["name"], 999), item["label"].lower(), item["name"].lower()))
    return catalog


def fallback_properties() -> list[dict[str, Any]]:
    return normalize_properties(
        [
            {"name": "email", "label": "Email", "description": "Primary contact email", "groupName": "contactinformation"},
            {"name": "firstname", "label": "First name", "description": "Contact first name", "groupName": "contactinformation"},
            {"name": "lastname", "label": "Last name", "description": "Contact last name", "groupName": "contactinformation"},
            {"name": "company", "label": "Company", "description": "Associated company name", "groupName": "companyinformation"},
            {"name": "jobtitle", "label": "Job title", "description": "Contact job title", "groupName": "contactinformation"},
            {"name": "phone", "label": "Phone", "description": "Primary phone number", "groupName": "contactinformation"},
            {"name": "lifecyclestage", "label": "Lifecycle stage", "description": "HubSpot lifecycle stage", "groupName": "contactinformation"},
        ]
    )


def hubspot_headers(access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": "venture-hubspot-google-sheets/1.0",
    }


def refresh_hubspot_access_token(refresh_token: str) -> dict[str, Any] | None:
    if not HUBSPOT_CLIENT_ID or not HUBSPOT_CLIENT_SECRET:
        log_error("HubSpot client credentials are missing; cannot refresh access token")
        return None
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": HUBSPOT_CLIENT_ID,
        "client_secret": HUBSPOT_CLIENT_SECRET,
    }
    try:
        response = requests.post(HUBSPOT_TOKEN_URL, data=data, timeout=20)
        response.raise_for_status()
        return response.json()
    except Exception as exc:
        log_error("HubSpot token refresh failed", exc)
        return None


def get_valid_connection(user_id: str) -> dict[str, Any] | None:
    connection = load_connection(user_id)
    if not connection:
        return None

    expires_at = connection.get("expires_at")
    if expires_at and int(expires_at) <= int(time.time()) + 60:
        refreshed = refresh_hubspot_access_token(str(connection.get("refresh_token", "")))
        if not refreshed or not refreshed.get("access_token"):
            return None
        save_connection_tokens(
            user_id=user_id,
            access_token=str(refreshed.get("access_token", "")),
            refresh_token=str(refreshed.get("refresh_token") or connection.get("refresh_token") or ""),
            expires_in=refreshed.get("expires_in"),
            portal_id=str(refreshed.get("hub_id") or connection.get("portal_id") or ""),
        )
        connection = load_connection(user_id)
    return connection


def fetch_hubspot_properties(access_token: str) -> list[dict[str, Any]] | None:
    params = {"limit": 500, "archived": "false"}
    try:
        response = requests.get(
            HUBSPOT_PROPERTIES_URL,
            headers=hubspot_headers(access_token),
            params=params,
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()
        return normalize_properties(data.get("results", []))
    except Exception as exc:
        log_error("HubSpot property fetch failed", exc)
        return None


def fetch_hubspot_contacts(access_token: str, selected_properties: list[str]) -> list[dict[str, Any]] | None:
    properties = list(dict.fromkeys([prop for prop in selected_properties if prop]))
    if "email" not in properties:
        properties.insert(0, "email")

    rows: list[dict[str, Any]] = []
    after: str | None = None
    max_rows = 1000
    try:
        while len(rows) < max_rows:
            params: dict[str, Any] = {
                "limit": 100,
                "archived": "false",
                "properties": ",".join(properties),
            }
            if after:
                params["after"] = after
            response = requests.get(
                HUBSPOT_CONTACTS_URL,
                headers=hubspot_headers(access_token),
                params=params,
                timeout=20,
            )
            response.raise_for_status()
            data = response.json()
            for item in data.get("results", []):
                item_properties = item.get("properties", {})
                row = {"hubspot_id": item.get("id", "")}
                for prop in properties:
                    row[prop] = item_properties.get(prop, "")
                rows.append(row)
                if len(rows) >= max_rows:
                    break
            after = (((data.get("paging") or {}).get("next") or {}).get("after"))
            if not after:
                break
        return rows
    except Exception as exc:
        log_error("HubSpot contact fetch failed", exc)
        return None


def build_csv(rows: list[dict[str, Any]], headers: list[str]) -> str:
    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: row.get(key, "") for key in headers})
    return buffer.getvalue()


def load_feed_url(export_key: str) -> str:
    return f"{url_for('sync', _external=True)}?format=csv&token={export_key}"


def load_formula(export_key: str) -> str:
    return f'=IMPORTDATA("{load_feed_url(export_key)}")'


def polar_checkout_url() -> str:
    if POLAR_PRODUCT_ID.startswith("http://") or POLAR_PRODUCT_ID.startswith("https://"):
        return POLAR_PRODUCT_ID
    return f"https://buy.polar.sh/{POLAR_PRODUCT_ID}"


def save_selection(user_id: str, sheet_name: str, selected_properties: list[str]) -> dict[str, Any]:
    filtered = [prop for prop in selected_properties if prop]
    unique_selected = []
    for prop in REQUIRED_PROPERTIES + filtered:
        if prop not in unique_selected:
            unique_selected.append(prop)
    return save_export_config(user_id, sheet_name, unique_selected)


def sync_export(user_id: str) -> dict[str, Any]:
    config = load_export_config(user_id)
    if not config:
        return {"ok": False, "error": "No export configuration found."}

    connection = get_valid_connection(user_id)
    if not connection:
        return {"ok": False, "error": "HubSpot is not connected or the access token expired."}

    try:
        selected_properties = json.loads(config.get("selected_properties") or "[]")
    except Exception as exc:
        log_error("Invalid property selection in database", exc)
        selected_properties = []

    selected_properties = [prop for prop in selected_properties if isinstance(prop, str) and prop.strip()]
    for required_prop in REQUIRED_PROPERTIES:
        if required_prop not in selected_properties:
            selected_properties.insert(0, required_prop)

    contacts = fetch_hubspot_contacts(str(connection.get("access_token", "")), selected_properties)
    if contacts is None:
        record_sync_run(
            user_id=user_id,
            status="failed",
            rows_exported=0,
            message="HubSpot contact fetch failed.",
            preview=[],
        )
        return {"ok": False, "error": "Unable to fetch HubSpot contacts."}
    headers = ["hubspot_id", *selected_properties]
    csv_text = build_csv(contacts, headers)
    preview = contacts[:5]
    update_export_metadata(user_id, len(contacts))
    record_sync_run(
        user_id=user_id,
        status="success",
        rows_exported=len(contacts),
        message="Export completed.",
        preview=preview,
    )
    return {
        "ok": True,
        "rows_exported": len(contacts),
        "headers": headers,
        "preview": preview,
        "csv": csv_text,
        "config": config,
    }


def sync_all_exports() -> None:
    for user_id in list_export_user_ids():
        try:
            result = sync_export(user_id)
            if result.get("ok"):
                app.logger.info("Background sync completed for user_id=%s rows=%s", user_id, result.get("rows_exported", 0))
            else:
                app.logger.error("Background sync failed for user_id=%s error=%s", user_id, result.get("error", "unknown"))
        except Exception as exc:
            log_error(f"Background sync job crashed for user_id={user_id}", exc)


def get_request_message() -> tuple[str, str]:
    return request.args.get("message", "").strip(), request.args.get("error", "").strip()


@app.before_request
def before_request() -> None:
    log_request()


@app.before_request
def _start_scheduler_once():
    if not hasattr(app, '_scheduler_started'):
        ensure_background_sync_job()
        app._scheduler_started = True


@app.errorhandler(HTTPException)
def handle_http_exception(exc: HTTPException):
    if is_api_path(request.path):
        return json_error(exc.description or "Request failed.", exc.code or 500)
    return exc.description, exc.code or 500


@app.errorhandler(Exception)
def handle_exception(exc: Exception):
    log_error("Unhandled exception", exc)
    if is_api_path(request.path):
        return json_error("An unexpected error occurred.", 500)
    return "Internal Server Error", 500


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/")
def index():
    user_id = get_user_id()
    message, error = get_request_message()
    connection = load_connection(user_id)
    config = load_export_config(user_id)
    properties = load_property_cache(user_id)
    if connection:
        live_properties = fetch_hubspot_properties(str(connection.get("access_token", "")))
        if live_properties:
            properties = live_properties
            save_property_cache(user_id, properties)
    if not properties:
        properties = fallback_properties()

    selected = []
    if config:
        try:
            selected = [prop for prop in json.loads(config.get("selected_properties") or "[]") if isinstance(prop, str)]
        except Exception as exc:
            log_error("Failed to parse selected properties", exc)
    if not selected:
        selected = [prop for prop in DEFAULT_SELECTED_PROPERTIES if prop in {item["name"] for item in properties}]
    if "email" not in selected:
        selected.insert(0, "email")

    property_names = {item["name"] for item in properties}
    selected = [prop for prop in selected if prop in property_names or prop in REQUIRED_PROPERTIES]
    selected_lookup = set(selected)
    recent_runs = fetch_recent_runs(user_id)
    feed_url = load_feed_url(config["export_key"]) if config else ""
    formula = load_formula(config["export_key"]) if config else ""
    latest_preview = []
    if recent_runs:
        try:
            latest_preview = json.loads(recent_runs[0].get("preview_json") or "[]")
        except Exception as exc:
            log_error("Failed to parse preview rows", exc)
            latest_preview = []

    state = {
        "hubspot_connected": bool(connection),
        "hubspot_configured": bool(HUBSPOT_CLIENT_ID and HUBSPOT_CLIENT_SECRET),
        "properties": properties,
        "selected_properties": selected,
        "selected_count": len(selected),
        "property_count": len(properties),
        "sheet_name": (config or {}).get("sheet_name", "HubSpot contacts"),
        "feed_url": feed_url,
        "formula": formula,
        "recent_runs": recent_runs,
        "latest_preview": latest_preview,
        "export_ready": bool(config and connection),
        "pay_url": url_for("pay"),
        "connect_url": url_for("connect"),
        "sync_url": url_for("sync"),
        "selected_lookup": selected_lookup,
        "required_properties": REQUIRED_PROPERTIES,
        "product_price_url": url_for("pay"),
    }
    return render_template("index.html", state=state, message=message, error=error)


@app.route("/connect")
def connect():
    if not HUBSPOT_CLIENT_ID or not HUBSPOT_CLIENT_SECRET:
        return json_error(
            "HubSpot OAuth is not configured. Set HUBSPOT_CLIENT_ID and HUBSPOT_CLIENT_SECRET.",
            500,
        )

    oauth_state = secrets.token_urlsafe(24)
    session["hubspot_oauth_state"] = oauth_state
    redirect_uri = url_for("callback", _external=True)
    try:
        auth_url = get_auth_url(HUBSPOT_CLIENT_ID, redirect_uri)
    except Exception as exc:
        log_error("HubSpot auth URL generation failed", exc)
        return json_error("Unable to start HubSpot OAuth right now.", 502)
    parts = list(urlsplit(auth_url))
    query = dict(parse_qsl(parts[3], keep_blank_values=True))
    query["state"] = oauth_state
    parts[3] = urlencode(query)
    return redirect(urlunsplit(parts))


@app.route("/callback")
def callback():
    user_id = get_user_id()
    expected_state = session.pop("hubspot_oauth_state", "")
    returned_state = request.args.get("state", "")
    error = request.args.get("error", "").strip()
    code = request.args.get("code", "").strip()

    if error:
        log_error(f"HubSpot OAuth callback error: {error}")
        return redirect(url_for("index", error=f"HubSpot OAuth failed: {error}"))

    if not code:
        return redirect(url_for("index", error="HubSpot OAuth callback did not return an authorization code."))

    if expected_state and returned_state and expected_state != returned_state:
        return redirect(url_for("index", error="HubSpot OAuth state mismatch. Please connect again."))

    redirect_uri = url_for("callback", _external=True)
    try:
        tokens = get_tokens(code, HUBSPOT_CLIENT_ID, HUBSPOT_CLIENT_SECRET, redirect_uri)
    except Exception as exc:
        log_error("HubSpot token exchange failed", exc)
        return redirect(url_for("index", error="HubSpot OAuth token exchange failed."))

    if not isinstance(tokens, dict) or tokens.get("error") or not tokens.get("access_token"):
        message = tokens.get("error", "HubSpot did not return an access token.") if isinstance(tokens, dict) else "HubSpot did not return an access token."
        return redirect(url_for("index", error=message))

    try:
        save_connection_tokens(
            user_id=user_id,
            access_token=str(tokens.get("access_token", "")),
            refresh_token=str(tokens.get("refresh_token", "")),
            expires_in=tokens.get("expires_in"),
            portal_id=str(tokens.get("hub_id") or tokens.get("portal_id") or ""),
        )
        app.logger.info("HubSpot connected for user_id=%s", user_id)
    except Exception as exc:
        log_error("Saving HubSpot tokens failed", exc)
        return redirect(url_for("index", error="HubSpot connected, but token storage failed."))

    connection = load_connection(user_id)
    if connection:
        properties = fetch_hubspot_properties(str(connection.get("access_token", "")))
        if properties:
            save_property_cache(user_id, properties)

    return redirect(url_for("index", message="HubSpot connected. Choose properties and save your export."))


@app.route("/submit", methods=["POST"])
def submit():
    user_id = get_user_id()
    connection = load_connection(user_id)
    if not connection:
        return json_error("Connect HubSpot before saving an export.", 400)

    payload = request.get_json(silent=True) or request.form.to_dict(flat=True)
    sheet_name = str(payload.get("sheet_name", "")).strip() or "HubSpot contacts"

    raw_selected = payload.get("selected_properties", [])
    if isinstance(raw_selected, str):
        try:
            raw_selected = json.loads(raw_selected)
        except Exception:
            raw_selected = [part.strip() for part in raw_selected.split(",") if part.strip()]
    if not isinstance(raw_selected, list):
        return json_error("selected_properties must be a list.", 400)

    property_cache = load_property_cache(user_id)
    if property_cache:
        property_names = {item["name"] for item in property_cache}
    else:
        property_names = {item["name"] for item in fallback_properties()}
    selected_properties: list[str] = []
    for prop in raw_selected:
        prop_name = str(prop).strip()
        if not prop_name:
            continue
        if not PROPERTY_NAME_RE.match(prop_name):
            return json_error(f"Invalid property name: {prop_name}", 400)
        if property_names and prop_name not in property_names and prop_name not in REQUIRED_PROPERTIES:
            return json_error(f"Unknown HubSpot property: {prop_name}", 400)
        if prop_name not in selected_properties:
            selected_properties.append(prop_name)

    if not selected_properties:
        return json_error("Select at least one HubSpot property.", 400)

    config = save_selection(user_id, sheet_name, selected_properties)
    sync_result = sync_export(user_id)
    if not sync_result.get("ok"):
        return json_error(sync_result.get("error", "Export sync failed."), 502)

    feed_url = load_feed_url(config["export_key"])
    formula = load_formula(config["export_key"])
    app.logger.info(
        "Export saved user_id=%s sheet_name=%s properties=%s rows=%s",
        user_id,
        sheet_name,
        selected_properties,
        sync_result.get("rows_exported", 0),
    )
    return jsonify(
        {
            "success": True,
            "sheet_name": sheet_name,
            "selected_properties": json.loads(config["selected_properties"]),
            "rows_exported": sync_result["rows_exported"],
            "feed_url": feed_url,
            "formula": formula,
            "preview": sync_result["preview"],
        }
    )


@app.route("/sync")
def sync():
    user_id = get_user_id()
    config = load_export_config(user_id)
    if not config:
        return json_error("No export configuration found.", 400)

    token = request.args.get("token", "").strip()
    if token and token != config.get("export_key"):
        return json_error("Invalid export token.", 403)
    if not token:
        return json_error("Export token is required.", 403)

    sync_result = sync_export(user_id)
    if not sync_result.get("ok"):
        return json_error(sync_result.get("error", "Sync failed."), 502)

    if request.args.get("format", "").lower() == "csv":
        response = Response(sync_result["csv"], mimetype="text/csv; charset=utf-8")
        response.headers["Cache-Control"] = "no-store"
        return response

    feed_url = load_feed_url(config["export_key"])
    return jsonify(
        {
            "success": True,
            "rows_exported": sync_result["rows_exported"],
            "sheet_name": config.get("sheet_name", "HubSpot contacts"),
            "feed_url": feed_url,
            "formula": load_formula(config["export_key"]),
            "preview": sync_result["preview"],
        }
    )


@app.route("/pay")
def pay():
    app.logger.info("Redirecting to Polar checkout for product_id=%s", POLAR_PRODUCT_ID)
    return redirect(polar_checkout_url())


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
