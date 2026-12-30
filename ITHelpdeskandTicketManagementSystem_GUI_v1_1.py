#! /usr/bin/env python3
"""Tkinter helpdesk, compatible with the v1.0 CLI JSON data format."""
import argparse
import copy
import csv
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import smtplib
import ssl
import statistics
import sys
import subprocess
import threading
import queue
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, font as tkfont
import tempfile
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

VERSION = "1.1.0-rc2-gui"
DATA_FILE = Path(__file__).resolve().with_name("TicketManagement.json")
PRIORITIES = ("Low", "Medium", "High")
STATUSES = ("Open", "Assigned", "In Progress", "Resolved", "Closed")
ACTIVE = STATUSES[:3]
CATEGORIES = ("Hardware", "Software", "Network", "Accounts", "Security", "Other")
ROLES = ("admin", "operator", "viewer")
DEFAULT_TARGETS = {
    "High": {"response_hours": 2, "resolution_hours": 24},
    "Medium": {"response_hours": 8, "resolution_hours": 72},
    "Low": {"response_hours": 24, "resolution_hours": 120},
}
# Original collections and key names are retained.
ID_FIELDS = {
    "customers": ("CustID", "CUST", 4),
    "technicians": ("TechID", "TECH", 4),
    "tickets": ("TicketID", "TKT", 6),
    "hardware_inventory": ("ID", "HW", 4),
    "software_inventory": ("ID", "SW", 4),
    "scheduled_maintenance": ("ID", "MNT", 4),
}
REQUIRED = {
    "customers": {"CustID", "firstName", "lastName", "phone", "email"},
    "technicians": {"TechID", "firstName", "lastName", "phoneNumber", "email"},
    "tickets": {"TicketID", "CustID", "issueDescription", "priority", "status"},
    "work_logs": {"TicketID", "TechID", "date"},
    "hardware_inventory": {"ID", "Name", "Description", "Date Added"},
    "software_inventory": {"ID", "Name", "Description", "Date Added"},
    "scheduled_maintenance": {"ID", "Scheduled Maintenance", "Date of Maintenance"},
    "helpdesk": {"ID", "Problem Description", "Date of Ticket"},
}
LIST_KEYS = tuple(REQUIRED) + ("maintenance_schedules", "service_reports", "audit_log", "users")


class DataError(Exception):
    """Storage is unavailable or invalid."""


class UserError(Exception):
    """An action could not be completed safely."""


def now():
    return datetime.now(timezone.utc)


def timestamp():
    return now().isoformat(timespec="seconds")


def parsed_time(value):
    try:
        result = datetime.fromisoformat(value)
        return result if result.tzinfo is not None else None
    except (ValueError, TypeError):
        return None


def valid_date(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except (ValueError, TypeError):
        return False


def default_data():
    data = {key: [] for key in LIST_KEYS}
    data.update(schema_version=2, counters={}, settings={"sla": copy.deepcopy(DEFAULT_TARGETS)})
    return data


def normalise_data(data):
    """Upgrade in memory only; preserve unrecognised fields and old identifiers."""
    if not isinstance(data, dict):
        raise DataError("Data must be a JSON object.")
    version = data.get("schema_version", 1)
    if type(version) is not int or not 1 <= version <= 2:
        raise DataError("Unsupported data schema; do not overwrite this file.")
    for key in LIST_KEYS:
        data.setdefault(key, [])
        if not isinstance(data[key], list) or any(not isinstance(row, dict) for row in data[key]):
            raise DataError(f"Invalid collection: {key}.")
    for key, fields in REQUIRED.items():
        for row in data[key]:
            if not fields <= row.keys() or any(not isinstance(row[f], str) for f in fields):
                raise DataError(f"Invalid record in {key}.")
    for log in data["work_logs"]:
        if not any(isinstance(log.get(k), str) for k in ("workDescription", "resolutionDescription")):
            raise DataError("Work log is missing its description.")
    for key, (field, _, _) in ID_FIELDS.items():
        ids = [row[field] for row in data[key]]
        if any(not value for value in ids) or len(ids) != len(set(ids)):
            raise DataError(f"Invalid or duplicate IDs in {key}.")
    data.setdefault("counters", {})
    if not isinstance(data["counters"], dict) or any(type(n) is not int or n < 0 for n in data["counters"].values()):
        raise DataError("Invalid ID counters.")
    # Reserve previously issued prefixed identifiers, even if they are later deleted.
    for collection, (field, prefix, _) in ID_FIELDS.items():
        highest = data["counters"].get(collection, 0)
        for record in data[collection]:
            match = re.fullmatch(re.escape(prefix.casefold()) + r"-(\d+)", record[field].casefold())
            if match:
                highest = max(highest, int(match[1]))
        if highest:
            data["counters"][collection] = highest
    data.setdefault("settings", {})
    if not isinstance(data["settings"], dict):
        raise DataError("Invalid settings.")
    data["settings"].setdefault("sla", copy.deepcopy(DEFAULT_TARGETS))
    targets = data["settings"]["sla"]
    if not isinstance(targets, dict):
        raise DataError("Invalid SLA settings.")
    for p in PRIORITIES:
        if not valid_targets(targets.get(p)):
            raise DataError(f"Invalid SLA settings for {p}.")
    for ticket in data["tickets"]:
        ticket.setdefault("category", "Uncategorised")
        if not isinstance(ticket["category"], str) or ("TechID" in ticket and ticket["TechID"] is not None and not isinstance(ticket["TechID"], str)):
            raise DataError("Invalid category or technician ID.")
        for field in ("created_at", "first_response_at", "resolved_at", "closed_at"):
            ticket.setdefault(field, None)
            if ticket[field] is not None and not parsed_time(ticket[field]):
                raise DataError(f"Invalid {field} in ticket {ticket['TicketID']}.")
        ticket.setdefault("history", [])
        if not isinstance(ticket["history"], list) or any(not isinstance(x, dict) for x in ticket["history"]):
            raise DataError("Invalid ticket history.")
        ticket.setdefault("sla", None)  # no invented historical targets
        if ticket["sla"] is not None and not valid_targets(ticket["sla"]):
            raise DataError("Invalid ticket SLA targets.")
        if ticket["status"] not in STATUSES or ticket["priority"] not in PRIORITIES:
            raise DataError(f"Invalid status or priority in ticket {ticket['TicketID']}.")
    for item in data["scheduled_maintenance"]:
        item.setdefault("status", "Scheduled")
        item.setdefault("completed_at", None)
        if item["status"] not in ("Scheduled", "Completed"):
            raise DataError("Invalid maintenance status.")
    usernames = set()
    for user in data["users"]:
        if (not isinstance(user.get("username"), str) or not user["username"]
                or user["username"].casefold() in usernames
                or user.get("role") not in ROLES or type(user.get("enabled")) is not bool
                or not isinstance(user.get("salt"), str) or not isinstance(user.get("hash"), str)
                or type(user.get("iterations")) is not int or not 100_000 <= user["iterations"] <= 2_000_000):
            raise DataError("Invalid user account.")
        try:
            if len(bytes.fromhex(user["salt"])) != 16 or len(bytes.fromhex(user["hash"])) != 32:
                raise ValueError
        except ValueError as exc:
            raise DataError("Invalid password hash.") from exc
        usernames.add(user["username"].casefold())
    if data["users"] and not any(u["enabled"] and u["role"] == "admin" for u in data["users"]):
        raise DataError("No enabled administrator account.")
    data["schema_version"] = 2
    return data


def valid_targets(target):
    return isinstance(target, dict) and all(
        type(target.get(k)) is int and 1 <= target[k] <= 8760
        for k in ("response_hours", "resolution_hours")
    )


def load_data(path=DATA_FILE):
    path = Path(path)
    try:
        with path.open(encoding="utf-8") as handle:
            return normalise_data(json.load(handle))
    except FileNotFoundError:
        return default_data()
    except (OSError, UnicodeError, json.JSONDecodeError, DataError) as exc:
        raise DataError(f"Could not load {path.name}; original file preserved: {exc}") from exc


def atomic_write(path, raw):
    path = Path(path)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix="." + path.name + "-", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def backup_dir(path):
    return path.parent / (path.stem + "_backups")


def make_backup(path):
    path = Path(path)
    if not path.exists():
        raise UserError("There is no saved data to back up yet.")
    folder = backup_dir(path)
    folder.mkdir(mode=0o700, exist_ok=True)
    tag = now().strftime("%Y%m%dT%H%M%S%fZ")
    destination = folder / f"{tag}-{secrets.token_hex(3)}.json"
    atomic_write(destination, path.read_bytes())
    return destination


def save_data(data, path=DATA_FILE):
    """Validate, back up the exact previous version, then atomically replace."""
    path = Path(path)
    try:
        normalise_data(data)
        raw = (json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        if path.exists():
            make_backup(path)
        atomic_write(path, raw)
    except (OSError, TypeError, ValueError, DataError, UserError) as exc:
        raise DataError(f"Save failed; previous data preserved: {exc}") from exc


@contextmanager
def session_lock(path):
    """One cooperating CLI instance at a time; OS releases lock on process exit."""
    lock_path = Path(str(path) + ".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise DataError("Another instance appears to be using this data file. Close it first.") from exc
        try:
            yield
        finally:
            # Closing the handle releases the lock. Keep filename to avoid unlink races.
            pass


def next_id(data, collection):
    field, prefix, digits = ID_FIELDS[collection]
    existing = {r[field].casefold() for r in data[collection]}
    number = data["counters"].get(collection, 0)
    for value in existing:
        match = re.fullmatch(re.escape(prefix.casefold()) + r"-(\d+)", value)
        if match:
            number = max(number, int(match[1]))
    while True:
        number += 1
        candidate = f"{prefix}-{number:0{digits}d}"
        if candidate.casefold() not in existing:
            data["counters"][collection] = number
            return candidate


def find(data, collection, value):
    field = ID_FIELDS[collection][0]
    value = value.strip()
    exact = next((r for r in data[collection] if r[field] == value), None)
    if exact is not None:
        return exact
    matches = [r for r in data[collection] if r[field].casefold() == value.casefold()]
    return matches[0] if len(matches) == 1 else None


def name_of(data, collection, value):
    if not value:
        return "Unassigned"
    record = find(data, collection, value)
    return f"{record['firstName']} {record['lastName']}" if record else f"Unknown ({value})"


def phone_valid(value):
    return bool(re.fullmatch(r"\+?[0-9 ()-]+", value)) and 7 <= sum(c.isdigit() for c in value) <= 15


def email_valid(value):
    # Basic format check only, not deliverability or complete RFC validation.
    return len(value) <= 254 and bool(re.fullmatch(r"[^\s@<>;,]+@[^\s@<>;,]+\.[^\s@<>;,.]+", value))


def csv_value(value):
    # Prevent spreadsheet programs from interpreting user-provided text as formulas.
    if value is None:
        return ""
    value = str(value)
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")) else value


def export_csv(path, fields, rows):
    path = Path(path).expanduser()
    # Exclusive creation prevents accidental overwrite (including data files).
    created = False
    try:
        with path.open("x", newline="", encoding="utf-8-sig") as handle:
            created = True
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows({k: csv_value(row.get(k)) for k in fields} for row in rows)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise UserError("That file already exists. Choose another filename.") from exc
    except (OSError, ValueError) as exc:
        if created:
            path.unlink(missing_ok=True)
        raise UserError(f"Export failed: {exc}") from exc
    return path


def hours_between(start, end):
    a, b = parsed_time(start), parsed_time(end)
    if a is None or b is None or b < a:
        return None
    return (b - a).total_seconds() / 3600


def sla_state(ticket, phase, when=None):
    created = parsed_time(ticket.get("created_at"))
    target = ticket.get("sla")
    if created is None or not target:
        return "Unknown"
    end = parsed_time(ticket.get("first_response_at" if phase == "response" else "resolved_at"))
    due = created + timedelta(hours=target[f"{phase}_hours"])
    if end is not None:
        return "Met" if end <= due else "Breached"
    if ticket["status"] not in ACTIVE:
        return "Unknown"
    return "Overdue" if (when or now()) > due else "Pending"


def new_ticket(data, customer, description, priority, category, actor, legacy=None):
    created = timestamp() if legacy is None else None
    ticket = {
        "TicketID": next_id(data, "tickets"), "CustID": customer["CustID"],
        "issueDescription": description, "priority": priority, "category": category,
        "status": "Open", "created_at": created, "first_response_at": None,
        "resolved_at": None, "closed_at": None, "history": [],
        "sla": copy.deepcopy(data["settings"]["sla"][priority]) if created else None,
    }
    if legacy is not None:
        ticket["legacy_reported_date"] = legacy["Date of Ticket"]
        ticket["legacy_helpdesk_id"] = legacy["ID"]
    ticket_event(ticket, actor, "Imported legacy helpdesk record" if legacy is not None else "Created")
    data["tickets"].append(ticket)
    return ticket


def ticket_event(ticket, actor, detail):
    ticket["history"].append({"at": timestamp(), "by": actor, "event": detail})


def set_password(user, password):
    salt = secrets.token_bytes(16)
    iterations = 600_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    user.update(salt=salt.hex(), hash=digest.hex(), iterations=iterations)


def verify_password(user, password):
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(user["salt"]), user["iterations"])
    return hmac.compare_digest(digest.hex(), user["hash"])


def send_email(config, recipient, subject, body):
    host, port, mode, sender, user, password = config
    if not email_valid(recipient):
        raise UserError("Customer email format is invalid. Update the customer record.")
    try:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = sender, recipient, subject
        msg.set_content(body)
        context = ssl.create_default_context()
        if mode == "ssl":
            connection = smtplib.SMTP_SSL(host, port, timeout=15, context=context)
        else:
            connection = smtplib.SMTP(host, port, timeout=15)
        with connection as smtp:
            if mode == "starttls":
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        # Never print SMTP exception strings that may contain sensitive credentials.
        raise UserError(f"Email delivery could not be confirmed ({type(exc).__name__}). Check SMTP settings.") from exc



# SMTP connection settings are stored separately from ticket data.
# This identical configuration code is kept in both standalone applications.
SMTP_FILE = Path(__file__).resolve().with_name("helpdesk_smtp.json")
SMTP_DEFAULTS = {
    "enabled": False, "host": "", "port": "", "mode": "starttls",
    "sender": "", "username": "", "password_source": "keyring",
}
SMTP_ENV = {
    "enabled": "HELPDESK_SMTP_ENABLED", "host": "HELPDESK_SMTP_HOST",
    "port": "HELPDESK_SMTP_PORT", "mode": "HELPDESK_SMTP_MODE",
    "sender": "HELPDESK_SMTP_FROM", "username": "HELPDESK_SMTP_USER",
    "password_source": "HELPDESK_SMTP_PASSWORD_SOURCE",
}


def validate_smtp_settings(values):
    """Accept only known non-secret settings; never include their values in errors."""
    if not isinstance(values, dict) or set(values) - set(SMTP_DEFAULTS):
        raise UserError("Invalid SMTP configuration fields. Never store passwords in this file.")
    settings = dict(SMTP_DEFAULTS, **values)
    enabled = settings["enabled"]
    if isinstance(enabled, str):
        if enabled.strip().casefold() not in ("true", "false", "yes", "no", "1", "0"):
            raise UserError("SMTP enabled must be true or false.")
        enabled = enabled.strip().casefold() in ("true", "yes", "1")
    if type(enabled) is not bool:
        raise UserError("SMTP enabled must be true or false.")
    settings["enabled"] = enabled
    for key in ("host", "mode", "sender", "username", "password_source"):
        value = settings[key]
        if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise UserError("SMTP text settings must be ordinary text without control characters.")
        settings[key] = value.strip()
    settings["mode"] = settings["mode"].lower()
    settings["password_source"] = settings["password_source"].lower()
    settings["host"] = settings["host"].lower()
    if settings["mode"] not in ("starttls", "ssl"):
        raise UserError("SMTP encryption must be starttls or ssl.")
    if settings["password_source"] not in ("keyring", "environment", "none"):
        raise UserError("Choose keyring, environment or none for SMTP authentication.")
    raw_port = settings["port"]
    if raw_port is None or raw_port == "":
        settings["port"] = ""
    elif type(raw_port) is int or isinstance(raw_port, str) and re.fullmatch(r"[0-9]+", raw_port.strip()):
        if isinstance(raw_port, str) and len(raw_port.strip()) > 5:
            raise UserError("SMTP port must be between 1 and 65535.")
        port = int(raw_port)
        if not 1 <= port <= 65535:
            raise UserError("SMTP port must be between 1 and 65535.")
        settings["port"] = port
    else:
        raise UserError("SMTP port must be blank or a whole number.")
    host = settings["host"]
    if host:
        # A plain hostname, IPv4 or IPv6 address only; no URL, userinfo or port.
        try:
            ipaddress.ip_address(host)
        except ValueError:
            labels = host.rstrip(".").split(".")
            if len(host) > 253 or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                                         for label in labels):
                raise UserError("Enter an SMTP hostname, not a URL or host:port.")
    if settings["sender"] and not email_valid(settings["sender"]):
        raise UserError("Enter a valid SMTP sender email address.")
    if settings["enabled"]:
        if not host or not settings["sender"]:
            raise UserError("Enabled SMTP requires a host and sender email address.")
        if settings["password_source"] == "none" and settings["username"]:
            raise UserError("Clear the username when authentication is set to none.")
        if settings["password_source"] != "none" and not settings["username"]:
            raise UserError("SMTP authentication requires a username.")
    return settings


def local_smtp_settings():
    """Read the local non-secret configuration, or start with SMTP disabled."""
    try:
        with SMTP_FILE.open(encoding="utf-8") as handle:
            values = json.load(handle)
    except FileNotFoundError:
        return dict(SMTP_DEFAULTS)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise UserError("Cannot read helpdesk_smtp.json. Check the local configuration.") from None
    return validate_smtp_settings(values)


def save_smtp_settings(values):
    """Save settings atomically, without storing credentials or modifying ticket data."""
    settings = validate_smtp_settings(values)
    try:
        raw = (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        atomic_write(SMTP_FILE, raw)
    except (OSError, ValueError, TypeError):
        raise UserError("Could not save the local SMTP configuration.") from None
    return "SMTP settings saved locally. Environment variables, if set, take precedence."


def smtp_settings():
    """Resolve configuration without reading credentials or opening an SMTP connection."""
    values = local_smtp_settings()
    existing_file = SMTP_FILE.is_file()
    for name, env in SMTP_ENV.items():
        if env in os.environ:
            values[name] = os.environ[env]
    # Preserve existing environment-only setups. A saved disabled configuration
    # is not implicitly enabled by leftover environment variables.
    if not existing_file and "HELPDESK_SMTP_ENABLED" not in os.environ:
        values["enabled"] = bool(os.getenv("HELPDESK_SMTP_HOST") or os.getenv("HELPDESK_SMTP_FROM"))
    if not existing_file and "HELPDESK_SMTP_PASSWORD_SOURCE" not in os.environ:
        values["password_source"] = "environment" if values["username"] else "none"
    settings = validate_smtp_settings(values)
    if not settings["enabled"]:
        return None
    settings["port"] = settings["port"] or (465 if settings["mode"] == "ssl" else 587)
    return settings


def smtp_config(settings=None):
    """Resolve a password only when a confirmed email is about to be sent."""
    if settings is None:
        settings = smtp_settings()
    if not settings:
        return None
    source = settings["password_source"]
    user = settings["username"] or None
    password = None
    if source == "environment":
        password = os.getenv("HELPDESK_SMTP_PASSWORD")
        if not password:
            raise UserError("Set HELPDESK_SMTP_PASSWORD in the application environment before sending.")
    elif source == "keyring":
        # Scope credentials to the configured server AND account. Never fall
        # back to an old, unscoped keyring item belonging to another server.
        try:
            child_env = dict(os.environ)
            child_env.pop("HELPDESK_SMTP_PASSWORD", None)
            result = subprocess.run(
                ["secret-tool", "lookup", "application", "it-helpdesk",
                 "smtp-host", settings["host"], "smtp-user", user],
                capture_output=True, text=True, timeout=15, check=False, env=child_env)
            if result.returncode == 0:
                password = result.stdout.rstrip("\r\n")
        except (OSError, subprocess.TimeoutExpired, UnicodeError, ValueError):
            pass
        if not password:
            raise UserError("SMTP password not found for this host/account. Unlock the Linux keyring and "
                            "store the matching credential as described in the README.")
    return settings["host"], settings["port"], settings["mode"], settings["sender"], user, password


def need(value, label):
    value = value.strip()
    if not value:
        raise UserError(f"{label} is required.")
    return value


def checked_date(value):
    if not valid_date(value):
        raise UserError("Enter a valid date in YYYY-MM-DD format.")
    return value


def password_pair(first, second):
    if len(first) < 12:
        raise UserError("Use at least 12 characters for the password.")
    if first != second:
        raise UserError("The passwords do not match.")
    return first


class Store:
    """GUI-independent application operations and transactional persistence."""
    def __init__(self, path):
        self.path = Path(path)
        self.data = load_data(self.path)
        self.actor, self.role = "local", "admin"

    def user(self, name):
        return next((u for u in self.data["users"] if u["username"].casefold() == name.casefold()), None)

    def login(self, name, password):
        user = self.user(name.strip())
        if user and user["enabled"] and verify_password(user, password):
            self.actor, self.role = user["username"], user["role"]
            return True
        return False

    def allowed(self, permission):
        return (permission in ("read", "self") or
                permission == "write" and self.role in ("admin", "operator") or
                permission == "admin" and self.role == "admin")

    def commit(self, action, fn, permission="write"):
        if not self.allowed(permission):
            raise UserError("You do not have permission for this action.")
        snapshot = copy.deepcopy(self.data)
        actor, role = self.actor, self.role
        try:
            result = fn()
            detail = result[0] if isinstance(result, tuple) else result
            if self.data != snapshot:
                if permission == "read":
                    raise UserError("Read-only action attempted to modify data.")
                self.data["audit_log"].append(
                    {"at": timestamp(), "by": self.actor, "action": action,
                     "detail": detail or "Updated records"})
                save_data(self.data, self.path)
            return result
        except Exception:
            self.data, self.actor, self.role = snapshot, actor, role
            raise

    def get(self, collection, identity):
        row = find(self.data, collection, identity)
        if row is None:
            raise UserError("The record no longer exists.")
        return row

    def person(self, collection, vals, identity=None):
        phonekey = "phone" if collection == "customers" else "phoneNumber"
        fields = {k: need(vals[k], k) for k in ("firstName", "lastName", phonekey, "email")}
        old = self.get(collection, identity) if identity else {}
        if fields[phonekey] != old.get(phonekey) and not phone_valid(fields[phonekey]):
            raise UserError("Enter a telephone number with 7–15 digits.")
        if fields["email"] != old.get("email") and not email_valid(fields["email"]):
            raise UserError("Enter a valid email address.")
        if identity:
            old.update(fields)
        else:
            identity = next_id(self.data, collection)
            fields[ID_FIELDS[collection][0]] = identity
            self.data[collection].append(fields)
        return f"Saved {identity}."

    def delete_person(self, collection, identity):
        row = self.get(collection, identity)
        key = ID_FIELDS[collection][0]
        refs = self.data["tickets"] + (self.data["work_logs"] if collection == "technicians" else [])
        if any(str(r.get(key, "")).casefold() == identity.casefold() for r in refs):
            raise UserError("Cannot delete a person referenced by a ticket or work log.")
        self.data[collection].remove(row)
        return f"Deleted {identity}."

    def ticket(self, vals, identity=None):
        desc = need(vals["issueDescription"], "Issue description")
        priority, category = vals["priority"], vals["category"]
        if priority not in PRIORITIES:
            raise UserError("Choose a valid priority.")
        if identity is None:
            if category not in CATEGORIES:
                raise UserError("Choose a valid category.")
            customer = self.get("customers", vals["CustID"])
            t = new_ticket(self.data, customer, desc, priority, category, self.actor)
            return f"Created {t['TicketID']}.", t["TicketID"]
        t = self.get("tickets", identity)
        if t["status"] not in ACTIVE:
            raise UserError("Reopen a completed ticket before editing.")
        if category not in CATEGORIES + (t["category"],):
            raise UserError("Choose a valid category.")
        changes = []
        if desc != t["issueDescription"]:
            changes.append(f"Issue edited (previous: {t['issueDescription']})")
        if priority != t["priority"]:
            changes.append(f"Priority: {t['priority']} -> {priority}")
            if t["sla"] is not None:
                t["sla"] = copy.deepcopy(self.data["settings"]["sla"][priority])
                changes.append("SLA targets updated from original creation time")
        if category != t["category"]:
            changes.append(f"Category: {t['category']} -> {category}")
        t.update(issueDescription=desc, priority=priority, category=category)
        if changes:
            ticket_event(t, self.actor, "; ".join(changes))
        return f"Updated {identity}." if changes else "No changes."

    def assign(self, identity, tech_id):
        t = self.get("tickets", identity)
        if t["status"] not in ACTIVE:
            raise UserError("Only active tickets can be assigned. Reopen the ticket first.")
        tech = self.get("technicians", tech_id)
        old = t.get("TechID", "Unassigned")
        if old == tech["TechID"]:
            return "Ticket is already assigned to that technician."
        t["TechID"] = tech["TechID"]
        if t["status"] == "Open":
            t["status"] = "Assigned"
        ticket_event(t, self.actor, f"Assigned: {old} -> {t['TechID']}")
        return f"Assigned {identity} to {tech_id}.", identity

    def transition(self, identity, action, reason=""):
        t = self.get("tickets", identity)
        old = t["status"]
        if action == "start":
            if old != "Assigned":
                raise UserError("Assign an open ticket before starting work.")
            t["status"] = "In Progress"
        elif action == "close":
            if old != "Resolved":
                raise UserError("Only resolved tickets can be closed.")
            t.update(status="Closed", closed_at=timestamp())
        elif action == "reopen":
            if old not in ("Resolved", "Closed"):
                raise UserError("Only resolved or closed tickets can be reopened.")
            reason = need(reason, "Reason")
            previous = f"previous resolution={t['resolved_at']}, closure={t['closed_at']}"
            assigned = t.get("TechID") and find(self.data, "technicians", t["TechID"])
            t.update(status="Assigned" if assigned else "Open", resolved_at=None, closed_at=None)
            if not assigned:
                t.pop("TechID", None)
            ticket_event(t, self.actor, f"Reopened: {old} -> {t['status']}; {reason}; {previous}")
        else:
            raise UserError("Invalid transition.")
        if action != "reopen":
            ticket_event(t, self.actor, f"Status: {old} -> {t['status']}")
        return f"{identity}: {t['status']}.", identity

    def work_log(self, identity, vals, resolution=False):
        t = self.get("tickets", identity)
        if t["status"] not in ACTIVE:
            raise UserError("Work cannot be added to resolved or closed tickets; reopen first.")
        if resolution and t["status"] not in ("Assigned", "In Progress"):
            raise UserError("Assign the ticket before resolving it.")
        tech = self.get("technicians", vals["TechID"])
        detail = need(vals["description"], "Description")
        work_date = checked_date(vals["date"])
        at = timestamp()
        self.data["work_logs"].append({
            "TicketID": identity, "TechID": tech["TechID"],
            "resolutionDescription" if resolution else "workDescription": detail,
            "date": work_date, "recorded_at": at, "recorded_by": self.actor})
        if t["first_response_at"] is None:
            t["first_response_at"] = at
        if resolution:
            t.update(status="Resolved", resolved_at=at)
        ticket_event(t, self.actor, ("Resolved" if resolution else "Work recorded") + f" by {tech['TechID']}")
        msg = f"{'Resolution' if resolution else 'Work log'} recorded for {identity}."
        return (msg, identity) if resolution else msg

    def link_legacy(self, index, vals):
        row = self.data["helpdesk"][index]
        if row.get("migrated_ticket_id"):
            raise UserError("This record is already linked.")
        if vals["priority"] not in PRIORITIES or vals["category"] not in CATEGORIES:
            raise UserError("Invalid ticket category or priority.")
        customer = self.get("customers", vals["CustID"])
        t = new_ticket(self.data, customer, row["Problem Description"], vals["priority"],
                       vals["category"], self.actor, legacy=row)
        row["migrated_ticket_id"] = t["TicketID"]
        return f"Linked {row['ID']} to {t['TicketID']}."

    def asset(self, collection, vals, identity=None):
        fields = {"Name": need(vals["Name"], "Name"),
                  "Description": need(vals["Description"], "Description"),
                  "Date Added": checked_date(vals["Date Added"])}
        if identity:
            self.get(collection, identity).update(fields)
        else:
            identity = next_id(self.data, collection)
            self.data[collection].append(dict(fields, ID=identity))
        return f"Saved {identity}."

    def delete_asset(self, collection, identity):
        self.data[collection].remove(self.get(collection, identity))
        return f"Removed {identity}."

    def maintenance(self, vals, identity=None):
        fields = {"Scheduled Maintenance": need(vals["Scheduled Maintenance"], "Description"),
                  "Date of Maintenance": checked_date(vals["Date of Maintenance"])}
        if identity:
            row = self.get("scheduled_maintenance", identity)
            if row["status"] == "Completed":
                raise UserError("Completed maintenance history cannot be edited.")
            row.update(fields)
        else:
            identity = next_id(self.data, "scheduled_maintenance")
            self.data["scheduled_maintenance"].append(
                dict(fields, ID=identity, status="Scheduled", completed_at=None))
        return f"Saved {identity}."

    def complete(self, identity, notes):
        row = self.get("scheduled_maintenance", identity)
        if row["status"] == "Completed":
            raise UserError("This task has already been completed.")
        row.update(status="Completed", completed_at=timestamp(), completed_by=self.actor,
                   completion_notes=notes)
        return f"Completed {identity}. History retained."

    def new_user(self, vals):
        username = need(vals["username"], "Username")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", username):
            raise UserError("Username must contain 1–40 letters, digits, dots, hyphens or underscores.")
        if self.user(username):
            raise UserError("Username already exists.")
        first = not self.data["users"]
        role = "admin" if first else vals["role"]
        if role not in ROLES:
            raise UserError("Invalid role.")
        user = {"username": username, "role": role, "enabled": True}
        set_password(user, password_pair(vals["password"], vals["confirm"]))
        self.data["users"].append(user)
        if first:
            self.actor, self.role = username, "admin"
        return f"Created {role} account: {username}."

    def manage_user(self, username, action, vals):
        user = self.user(username)
        if not user:
            raise UserError("Account not found.")
        if username.casefold() == self.actor.casefold():
            raise UserError("You cannot disable or change your own role. Use Change own password.")
        if action == "Change role":
            if vals["role"] not in ROLES:
                raise UserError("Invalid role.")
            user["role"] = vals["role"]
        elif action == "Enable":
            user["enabled"] = True
        elif action == "Disable":
            user["enabled"] = False
        elif action == "Reset password":
            set_password(user, password_pair(vals["password"], vals["confirm"]))
        else:
            raise UserError("Invalid account action.")
        return f"{action}: {username}."

    def change_password(self, vals):
        user = self.user(self.actor)
        if not user:
            raise UserError("Create an administrator account first.")
        if not verify_password(user, vals["current"]):
            raise UserError("Current password is incorrect.")
        set_password(user, password_pair(vals["password"], vals["confirm"]))
        return f"Password updated for {self.actor}."

    def configure_sla(self, priority, vals):
        try:
            target = {key: int(vals[key]) for key in ("response_hours", "resolution_hours")}
        except ValueError:
            raise UserError("Enter whole numbers of hours.")
        if priority not in PRIORITIES or not valid_targets(target) or target["response_hours"] > target["resolution_hours"]:
            raise UserError("Use 1–8760 hours; response must not exceed resolution.")
        self.data["settings"]["sla"][priority] = target
        return f"Updated {priority} SLA targets."

    def restore(self, path):
        if not path.is_file():
            raise UserError("The selected backup no longer exists.")
        try:
            with path.open(encoding="utf-8") as handle:
                replacement = normalise_data(json.load(handle))
        except (OSError, UnicodeError, json.JSONDecodeError, DataError) as exc:
            raise DataError(f"Could not restore backup: {exc}") from exc
        replacement["users"] = self.data["users"]
        replacement["audit_log"] = self.data["audit_log"]
        for collection, number in self.data["counters"].items():
            replacement["counters"][collection] = max(replacement["counters"].get(collection, 0), number)
        self.data = replacement
        return f"Restored {path.name}."

    def email_preview(self, identity):
        ticket = self.get("tickets", identity)
        customer = self.get("customers", ticket["CustID"])
        if not email_valid(customer["email"]):
            raise UserError("Customer email is invalid. Update the customer record.")
        subject = f"Helpdesk ticket {identity} – {ticket['status']}"
        body = (f"Hello {customer['firstName']},\n\nThis is an update on your support ticket.\n"
                f"Ticket: {identity}\nStatus: {ticket['status']}\nPriority: {ticket['priority']}\n\n"
                "Kind regards,\nIT Helpdesk\n")
        return customer["email"], subject, body

    def record_email(self, identity):
        ticket_event(self.get("tickets", identity), self.actor,
                     "Customer status email accepted by SMTP server")
        return f"Status email accepted by SMTP server for {identity}."


def ticket_rows(data):
    return [dict(t, customer=name_of(data, "customers", t["CustID"]),
                 technician=name_of(data, "technicians", t.get("TechID")),
                 response_sla=sla_state(t, "response"), resolution_sla=sla_state(t, "resolution"),
                 created=t["created_at"][:10] if t["created_at"] else t.get("legacy_reported_date", ""))
            for t in data["tickets"]]


def report_data(data, report):
    if report == "Resolution report":
        fields = ["Ticket ID", "Technician ID", "Technician", "Resolution", "Date"]
        rows = [{"Ticket ID": log["TicketID"], "Technician ID": log["TechID"],
                 "Technician": name_of(data, "technicians", log["TechID"]),
                 "Resolution": log["resolutionDescription"], "Date": log["date"]}
                for log in data["work_logs"] if "resolutionDescription" in log]
        return fields, rows, f"{len(rows)} resolution entries"
    if report == "Technician activity":
        fields = ["Technician ID", "Technician", "Active assigned tickets", "Work log entries", "Resolution entries"]
        rows = []
        for tech in data["technicians"]:
            identity = tech["TechID"]
            logs = [l for l in data["work_logs"] if l["TechID"].casefold() == identity.casefold()]
            assigned = [t for t in data["tickets"] if str(t.get("TechID", "")).casefold() == identity.casefold()
                        and t["status"] in ACTIVE]
            rows.append(dict(zip(fields, [identity, f"{tech['firstName']} {tech['lastName']}", len(assigned),
                         sum("workDescription" in l for l in logs), sum("resolutionDescription" in l for l in logs)])))
        return fields, rows, "Counts are entries, not unique resolved tickets or a productivity ranking."
    if report == "SLA report":
        fields = ["Ticket ID", "Priority", "Status", "Response due UTC", "Resolution due UTC", "Response SLA", "Resolution SLA"]
        rows = []
        for t in data["tickets"]:
            created, targets = parsed_time(t["created_at"]), t["sla"]
            due = [(created + timedelta(hours=targets[f"{phase}_hours"])).isoformat() if created and targets else ""
                   for phase in ("response", "resolution")]
            rows.append(dict(zip(fields, [t["TicketID"], t["priority"], t["status"], *due,
                                         sla_state(t, "response"), sla_state(t, "resolution")])))
        summary = []
        for phase in ("Response SLA", "Resolution SLA"):
            counts = Counter(r[phase] for r in rows)
            summary.append(phase + ": " + "  |  ".join(f"{s} {counts[s]}" for s in ("Met", "Pending", "Overdue", "Breached", "Unknown")))
        return fields, rows, "\n".join(summary)
    fields = ["Ticket ID", "Customer ID", "Customer", "Technician ID", "Technician", "Issue", "Category", "Priority",
              "Status", "Created UTC", "First response UTC", "Resolved UTC", "Closed UTC", "Legacy reported date",
              "Response hours", "Resolution hours", "Response SLA", "Resolution SLA"]
    rows, responses, resolutions = [], [], []
    for t in data["tickets"]:
        response, resolution = hours_between(t["created_at"], t["first_response_at"]), hours_between(t["created_at"], t["resolved_at"])
        if response is not None:
            responses.append(response)
        if resolution is not None:
            resolutions.append(resolution)
        rows.append(dict(zip(fields, [t["TicketID"], t["CustID"], name_of(data, "customers", t["CustID"]),
            t.get("TechID", ""), name_of(data, "technicians", t.get("TechID")), t["issueDescription"],
            t["category"], t["priority"], t["status"], t["created_at"], t["first_response_at"], t["resolved_at"],
            t["closed_at"], t.get("legacy_reported_date", ""), f"{response:.2f}" if response is not None else "",
            f"{resolution:.2f}" if resolution is not None else "", sla_state(t, "response"), sla_state(t, "resolution")])))
    stats = "  |  ".join(f"{label}: {statistics.mean(values):.2f} h ({len(values)} known)" if values else f"{label}: Unknown"
                       for label, values in (("Average recorded response", responses), ("Average resolution", resolutions)))
    return fields, rows, stats + "\nResponse = first logged work/resolution. Resolution is measured from original creation, including reopened time. Unknown timestamps are excluded."


# ------------------------------- Tkinter UI -------------------------------

BG, NAV, INK, MUTED, ACCENT = "#f1f5f9", "#14283b", "#17324a", "#536879", "#087e83"
TICKET_COLUMNS = [
    ("TicketID", "Ticket ID", 125), ("status", "Status", 110), ("priority", "Priority", 74),
    ("category", "Category", 105), ("customer", "Customer", 150),
    ("technician", "Technician", 150), ("issueDescription", "Issue", 260),
    ("response_sla", "Response SLA", 110), ("resolution_sla", "Resolution SLA", 120),
    ("created", "Created", 100)]


def field(key, label, value="", kind="entry"):
    return key, label, value, kind


class Form(tk.Toplevel):
    """Modal form with validation performed before the form closes."""
    def __init__(self, parent, title, fields, submit=None, note=None, button="Save"):
        super().__init__(parent)
        self.withdraw()
        self.title(title)
        if parent.winfo_viewable():
            self.transient(parent)
        self.resizable(True, True)
        self.result = None
        self.controls = {}
        body = ttk.Frame(self, padding=20)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text=title, style="Heading.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))
        n = 1
        if note:
            ttk.Label(body, text=note, wraplength=500, style="Muted.TLabel").grid(row=n, column=0, columnspan=2, sticky="w", pady=(0, 12))
            n += 1
        first = None
        for key, label, value, kind in fields:
            ttk.Label(body, text=label).grid(row=n, column=0, sticky="nw", padx=(0, 14), pady=8)
            if kind == "text":
                control = tk.Text(body, width=45, height=5, wrap="word", font=("TkDefaultFont", 11), relief="solid", borderwidth=1)
                control.insert("1.0", str(value or ""))
            else:
                initial = tk.StringVar(value=str(value if value is not None else ""))
                if isinstance(kind, (tuple, list)):
                    control = ttk.Combobox(body, textvariable=initial, values=kind, state="readonly", width=40)
                else:
                    control = ttk.Entry(body, textvariable=initial, width=40, show="•" if kind == "password" else "")
                control.variable = initial
            control.grid(row=n, column=1, sticky="ew", pady=6)
            self.controls[key] = (control, kind)
            if kind != "text":
                control.bind("<Return>", lambda e: self.accept())
            if first is None:
                first = control
            n += 1
        self.error = ttk.Label(body, text="", foreground="#a32d29", wraplength=510)
        self.error.grid(row=n, column=0, columnspan=2, sticky="w", pady=(6, 8))
        buttons = ttk.Frame(body)
        buttons.grid(row=n+1, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text=button, style="Accent.TButton", command=self.accept).pack(side="left")
        self.submit = submit
        self.bind("<Escape>", lambda e: self.destroy())
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.update_idletasks()
        self.geometry(f"+{max(0, parent.winfo_rootx()+70)}+{max(0,parent.winfo_rooty()+50)}")
        self.deiconify()
        self.wait_visibility()
        self.grab_set()
        if first:
            first.focus_set()
        self.wait_window()

    def accept(self):
        values = {key: (c.get("1.0", "end-1c") if kind == "text" else c.variable.get())
                  for key, (c, kind) in self.controls.items()}
        try:
            self.result = self.submit(values) if self.submit else values
        except (UserError, DataError, OSError, ValueError) as exc:
            self.error.configure(text=str(exc))
            return
        self.destroy()


def display_cell(value):
    """Keep the existing one-line table display without changing stored data."""
    return str(value if value is not None else "").replace("\n", " ⏎ ")


def column_minimum(base_width, heading, values, measure_heading, measure_cell):
    """Size for actual rendered fonts, not a fixed DPI or character estimate.

    Very long free-text records are intentionally capped for usability; the
    full record remains available in the detail view and exported reports.
    """
    padding = 24
    heading_width = measure_heading(heading) + padding
    cap = max(360, base_width * 2, heading_width)
    width = max(base_width, heading_width)
    for value in set(values):
        width = max(width, min(cap, measure_cell(value[:512]) + padding))
        if width >= cap:
            break
    return width


class Table(ttk.Frame):
    def __init__(self, parent, columns, height=15):
        super().__init__(parent)
        self.columns = columns
        self.rows = {}
        self.tree = ttk.Treeview(self, columns=[k for k, _, _ in columns], show="headings",
                                 selectmode="browse", height=height)
        y = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        x = ttk.Scrollbar(self, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=y.set, xscrollcommand=x.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        y.grid(row=0, column=1, sticky="ns")
        x.grid(row=1, column=0, sticky="ew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.tree.tag_configure("even", background="#ffffff")
        self.tree.tag_configure("odd", background="#f3f7fa")
        style = ttk.Style(self)
        self.cell_font = tkfont.Font(root=self, font=style.lookup("Treeview", "font") or "TkDefaultFont")
        self.heading_font = tkfont.Font(root=self, font=style.lookup("Treeview.Heading", "font") or "TkDefaultFont")
        for key, title, width in columns:
            self.tree.heading(key, text=title, command=lambda k=key: self.sort(k))
        self.fit_columns([])
        self.sort_key, self.reverse = None, False

    def fit_columns(self, displayed_rows):
        # Stretch on wide displays; when narrow, keep measured minimum widths
        # and let the existing horizontal scrollbar reveal remaining columns.
        for index, (key, title, base_width) in enumerate(self.columns):
            width = column_minimum(base_width, title, (row[index] for row in displayed_rows),
                                   self.heading_font.measure, self.cell_font.measure)
            self.tree.column(key, width=width, minwidth=width, stretch=True)

    def sort(self, key):
        self.reverse = not self.reverse if self.sort_key == key else False
        self.sort_key = key
        rows = list(self.rows.values())
        self.fill(rows)

    def fill(self, rows):
        if self.sort_key:
            rows = sorted(rows, key=lambda r: str(r.get(self.sort_key, "")).casefold(), reverse=self.reverse)
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)
        self.rows = {}
        rows = list(rows)
        displayed_rows = [[display_cell(row.get(k)) for k, _, _ in self.columns] for row in rows]
        self.fit_columns(displayed_rows)
        for i, (row, displayed) in enumerate(zip(rows, displayed_rows)):
            iid = str(i)
            self.rows[iid] = row
            self.tree.insert("", "end", iid=iid, values=displayed,
                tags=("even" if i % 2 == 0 else "odd",))

    def selected(self):
        selection = self.tree.selection()
        if not selection:
            raise UserError("Select a record first.")
        return self.rows[selection[0]]


def show_text(parent, title, content):
    window = tk.Toplevel(parent)
    window.title(title)
    window.geometry("790x570")
    window.minsize(420, 300)
    window.transient(parent)
    box = ttk.Frame(window, padding=16)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text=title, style="Heading.TLabel").pack(anchor="w", pady=(0, 10))
    wrap = ttk.Frame(box)
    wrap.pack(fill="both", expand=True)
    text = tk.Text(wrap, wrap="word", font=("TkDefaultFont", 11), relief="flat", padx=12, pady=10)
    scroll = ttk.Scrollbar(wrap, command=text.yview)
    text.configure(yscrollcommand=scroll.set)
    text.pack(side="left", fill="both", expand=True)
    scroll.pack(side="right", fill="y")
    text.insert("1.0", content)
    text.configure(state="disabled")
    ttk.Button(box, text="Close", command=window.destroy).pack(anchor="e", pady=(10, 0))
    window.bind("<Escape>", lambda e: window.destroy())


class App:
    PAGES = ("Dashboard", "Tickets", "Customers", "Technicians", "Work logs",
             "Hardware", "Software", "Maintenance", "Reports", "Administration")

    def __init__(self, root, store):
        self.root, self.store = root, store
        self.page = "Dashboard"
        self.busy = False
        self.status = tk.StringVar(value="Ready")
        self.root.title(f"IT Helpdesk & Ticket Management | {VERSION}")
        self.root.geometry("1240x770")
        self.root.minsize(1000, 660)
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure(".", font=("TkDefaultFont", 10), background=BG, foreground=INK)
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=INK)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Heading.TLabel", font=("TkDefaultFont", 17, "bold"))
        style.configure("TButton", padding=(10, 7))
        style.configure("Accent.TButton", background=ACCENT, foreground="white")
        style.map("Accent.TButton", background=[("active", "#07656b"), ("disabled", "#b3c8ca")],
                  foreground=[("disabled", "#edf4f4")])
        row_font = tkfont.Font(root=root, font=("TkDefaultFont", 10))
        style.configure("Treeview", font=("TkDefaultFont", 10),
                        rowheight=max(30, row_font.metrics("linespace") + 12),
                        fieldbackground="white", borderwidth=0)
        style.configure("Treeview.Heading", background="#dfe9ef", font=("TkDefaultFont", 10, "bold"), padding=6)
        style.map("Treeview", background=[("selected", "#c5e9e8")], foreground=[("selected", INK)])
        self.root.withdraw()
        if store.data["users"]:
            if not self.authenticate():
                root.destroy()
                return
        self.build()
        root.deiconify()
        self.show("Dashboard")

    def authenticate(self):
        attempts = 0
        def login(vals):
            nonlocal attempts
            if self.store.login(vals["username"], vals["password"]):
                return True
            attempts += 1
            if attempts >= 3:
                return False
            raise UserError("Login failed. Check your username and password.")
        return Form(self.root, "Sign in to Helpdesk", [
            field("username", "Username"), field("password", "Password", "", "password")],
            submit=login, button="Sign in", note="Enter your application account credentials.").result is True

    def close(self):
        if not self.busy:
            self.root.destroy()

    def build(self):
        shell = ttk.Frame(self.root)
        shell.pack(fill="both", expand=True)
        nav = tk.Frame(shell, bg=NAV, width=205)
        nav.pack(side="left", fill="y")
        nav.pack_propagate(False)
        header = tk.Label(nav, text="IT HELPDESK", bg=NAV, fg="white", font=("TkDefaultFont", 15, "bold"))
        header.pack(anchor="w", padx=18, pady=(20, 4))
        subtitle = tk.Label(nav, text="Ticket management", bg=NAV, fg="#b6cad8", font=("TkDefaultFont", 10))
        subtitle.pack(anchor="w", padx=18, pady=(0, 14))
        self.nav = {}
        for page in self.PAGES:
            btn = tk.Button(nav, text=page, anchor="w", bg=NAV, fg="#d7e6ef", activebackground="#25475c",
                            activeforeground="white", relief="flat", borderwidth=0, padx=18, pady=6,
                            command=lambda p=page: self.show(p), cursor="hand2")
            btn.pack(fill="x", padx=6)
            self.nav[page] = btn
        # Classic Tk buttons can use a different system font from ttk; measure
        # the requested pixel width of the actual widgets, including padding.
        nav_width = max(205, header.winfo_reqwidth() + 36, subtitle.winfo_reqwidth() + 36,
                        *(button.winfo_reqwidth() + 12 for button in self.nav.values())) + 8
        nav.configure(width=nav_width)
        self.user_label = tk.Label(nav, bg=NAV, fg="#b6cad8", justify="left", anchor="w",
                                   wraplength=nav_width - 36)
        self.user_label.pack(side="bottom", fill="x", padx=18, pady=14)
        content = ttk.Frame(shell, padding=(22, 18, 22, 12))
        content.pack(side="left", fill="both", expand=True)
        top = ttk.Frame(content)
        top.pack(fill="x", pady=(0, 14))
        self.title = ttk.Label(top, style="Heading.TLabel")
        self.title.pack(side="left")
        ttk.Button(top, text="Refresh", command=lambda: self.show(self.page)).pack(side="right")
        self.body = ttk.Frame(content)
        self.body.pack(fill="both", expand=True)
        ttk.Separator(content).pack(fill="x", pady=(12, 8))
        ttk.Label(content, textvariable=self.status, style="Muted.TLabel", wraplength=950).pack(anchor="w")
        self.root.bind("<Control-r>", lambda e: self.show(self.page))

    def safe(self, fn):
        if self.busy:
            return
        try:
            return fn()
        except (UserError, DataError, OSError, ValueError) as exc:
            messagebox.showerror("Helpdesk", str(exc), parent=self.root)

    def button(self, parent, title, fn, permission="read", accent=False):
        btn = ttk.Button(parent, text=title, command=lambda: self.safe(fn),
                         style="Accent.TButton" if accent else "TButton")
        if not self.store.allowed(permission):
            btn.configure(state="disabled")
        btn.pack(side="left", padx=(0, 6), pady=2)
        return btn

    def toolbar(self):
        bar = ttk.Frame(self.body)
        bar.pack(fill="x", pady=(0, 8))
        return bar

    def show(self, page):
        if self.busy:
            return
        self.page = page
        self.title.configure(text=page)
        self.user_label.configure(text=f"{self.store.actor}  ·  {self.store.role}\nGUI {VERSION}")
        for title, btn in self.nav.items():
            btn.configure(bg=ACCENT if page == title else NAV, fg="white" if page == title else "#d7e6ef")
        for child in self.body.winfo_children():
            child.destroy()
        pages = {"Dashboard": self.dashboard, "Tickets": self.tickets,
                 "Customers": lambda: self.people("customers"), "Technicians": lambda: self.people("technicians"),
                 "Work logs": self.logs, "Hardware": lambda: self.assets("hardware_inventory"),
                 "Software": lambda: self.assets("software_inventory"), "Maintenance": self.maintenance,
                 "Reports": self.reports, "Administration": self.admin}
        pages[page]()

    def done(self, result, notify=True):
        if result is None:
            return
        message, identity = result if isinstance(result, tuple) else (result, None)
        self.status.set(message)
        self.show(self.page)
        if identity and notify:
            self.safe(lambda: self.email(identity, optional=True))

    def action(self, title, fn, permission="write"):
        self.done(self.store.commit(title, fn, permission))

    def form_action(self, title, fields, fn, permission="write", note=None, button="Save"):
        result = Form(self.root, title, fields,
                      submit=lambda vals: self.store.commit(title, lambda: fn(vals), permission),
                      note=note, button=button).result
        self.done(result)

    def confirm(self, question):
        return messagebox.askyesno("Confirm", question, parent=self.root, default="no")

    def filtered_table(self, columns, get_rows, details=None):
        row = ttk.Frame(self.body)
        row.pack(fill="x", pady=(0, 8))
        ttk.Label(row, text="Search").pack(side="left", padx=(0, 8))
        query = tk.StringVar()
        ttk.Entry(row, textvariable=query, width=35).pack(side="left")
        count = ttk.Label(row, style="Muted.TLabel")
        count.pack(side="right")
        table = Table(self.body, columns)
        table.pack(fill="both", expand=True)
        def refresh(*_):
            q = query.get().strip().casefold()
            rows = [r for r in get_rows() if not q or q in " ".join(str(r.get(k, "")) for k, _, _ in columns).casefold()]
            table.fill(rows)
            count.configure(text=f"{len(rows)} record(s)")
        query.trace_add("write", refresh)
        refresh()
        if details:
            table.tree.bind("<Double-1>", lambda e: self.safe(lambda: details(table.selected())))
        return table

    def dashboard(self):
        data = self.store.data
        active = [t for t in data["tickets"] if t["status"] in ACTIVE]
        high = [t for t in active if t["priority"] == "High"]
        overdue = [t for t in active if any(sla_state(t, p) in ("Overdue", "Breached") for p in ("response", "resolution"))]
        cards = ttk.Frame(self.body)
        cards.pack(fill="x", pady=(0, 16))
        metrics = [("Active tickets", len(active), INK), ("High priority", len(high), "#a54129"),
                   ("SLA attention", len(overdue), "#a54129"),
                   ("Resolved", sum(t["status"] == "Resolved" for t in data["tickets"]), ACCENT)]
        for i, (label, value, color) in enumerate(metrics):
            card = tk.Frame(cards, bg="white", padx=14, pady=14, highlightthickness=1, highlightbackground="#dce5e9")
            card.grid(row=0, column=i, sticky="nsew", padx=(0, 8))
            cards.columnconfigure(i, weight=1)
            tk.Label(card, text=label, bg="white", fg=MUTED, font=("TkDefaultFont", 10)).pack(anchor="w")
            tk.Label(card, text=str(value), bg="white", fg=color, font=("TkDefaultFont", 25, "bold")).pack(anchor="w")
        counts = Counter(t["status"] for t in data["tickets"])
        ttk.Label(self.body, text="Ticket status", font=("TkDefaultFont", 12, "bold")).pack(anchor="w")
        ttk.Label(self.body, text="   •   ".join(f"{s}: {counts[s]}" for s in STATUSES), wraplength=900).pack(anchor="w", pady=(5, 6))
        active_priority = Counter(t["priority"] for t in active)
        ttk.Label(self.body, text="Active by priority:  " + "  |  ".join(f"{p}: {active_priority[p]}" for p in reversed(PRIORITIES))).pack(anchor="w", pady=(0, 10))
        today = date.today().isoformat()
        end = (date.today()+timedelta(days=30)).isoformat()
        pending = [r for r in data["scheduled_maintenance"] if r["status"] == "Scheduled" and valid_date(r["Date of Maintenance"])]
        late = sum(r["Date of Maintenance"] < today for r in pending)
        upcoming = sum(today <= r["Date of Maintenance"] <= end for r in pending)
        ttk.Label(self.body, text=f"Maintenance: {upcoming} due within 30 days  |  {late} overdue").pack(anchor="w")
        ttk.Label(self.body, text=f"Customers: {len(data['customers'])}  |  Technicians: {len(data['technicians'])}  |  Hardware: {len(data['hardware_inventory'])}  |  Software: {len(data['software_inventory'])}").pack(anchor="w", pady=(5, 10))
        unlinked = sum(not r.get("migrated_ticket_id") for r in data["helpdesk"])
        if unlinked:
            ttk.Label(self.body, text=f"{unlinked} legacy helpdesk record(s) awaiting linkage.", foreground="#a54129").pack(anchor="w")
        bar = self.toolbar()
        ttk.Label(bar, text="Active high-priority tickets", font=("TkDefaultFont", 12, "bold")).pack(side="left", padx=(0, 12))
        self.button(bar, "All tickets", lambda: self.show("Tickets"))
        table = Table(self.body, TICKET_COLUMNS)
        table.pack(fill="both", expand=True)
        table.fill([t for t in ticket_rows(data) if t["status"] in ACTIVE and t["priority"] == "High"])
        table.tree.bind("<Double-1>", lambda e: self.safe(lambda: self.ticket_detail(table.selected()["TicketID"])))
        ttk.Label(self.body, text=f"Data file: {self.store.path}", style="Muted.TLabel", wraplength=900).pack(anchor="w", pady=(8, 0))

    def people(self, collection):
        key = ID_FIELDS[collection][0]
        phone = "phone" if collection == "customers" else "phoneNumber"
        fields = [(key, "ID", 125), ("firstName", "First name", 145), ("lastName", "Last name", 145),
                  (phone, "Telephone", 160), ("email", "Email", 270)]
        bar = self.toolbar()
        self.button(bar, "Add", lambda: edit(None), "write", True)
        self.button(bar, "Edit selected", lambda: edit(table.selected()), "write")
        self.button(bar, "Delete selected", lambda: delete(table.selected()), "admin")
        table = self.filtered_table(fields, lambda: self.store.data[collection],
                                    lambda r: show_text(self.root, r[key], "\n".join(f"{label}: {r.get(k, '')}" for k, label, _ in fields)))
        def edit(record):
            record = record or {}
            self.form_action("Edit contact" if record.get(key) else "Add contact",
                [field(k, label, record.get(k, "")) for k, label, _ in fields[1:]],
                lambda vals: self.store.person(collection, vals, record.get(key)))
        def delete(record):
            if self.confirm(f"Delete {record[key]} – {record['firstName']} {record['lastName']}?"):
                self.action("Delete contact", lambda: self.store.delete_person(collection, record[key]), "admin")

    def choices(self, collection, default=None, optional=False):
        key = ID_FIELDS[collection][0]
        mapping = {f"{r[key]}  |  {r['firstName']} {r['lastName']}": r[key] for r in self.store.data[collection]}
        if optional:
            mapping = {"Any": "", **mapping}
        if not mapping:
            raise UserError(f"Add a {'customer' if collection == 'customers' else 'technician'} first.")
        selected = next((label for label, ident in mapping.items() if ident == default), next(iter(mapping)))
        return mapping, selected

    def tickets(self):
        bar = self.toolbar()
        self.button(bar, "New ticket", lambda: self.edit_ticket(), "write", True)
        self.button(bar, "Details", lambda: self.ticket_detail(selected()), "read")
        self.button(bar, "Edit", lambda: self.edit_ticket(selected()), "write")
        self.button(bar, "Assign", lambda: self.assign(selected()), "write")
        self.button(bar, "Start", lambda: self.transition(selected(), "start"), "write")
        self.button(bar, "Resolve", lambda: self.add_work(selected(), True), "write")
        bar2 = self.toolbar()
        self.button(bar2, "Close", lambda: self.transition(selected(), "close"), "write")
        self.button(bar2, "Reopen", lambda: self.transition(selected(), "reopen"), "write")
        self.button(bar2, "Add work log", lambda: self.add_work(selected()), "write")
        self.button(bar2, "Send status email", lambda: self.email(selected()), "write")
        self.button(bar2, "Link legacy record", self.legacy, "write")
        filterbar = ttk.Frame(self.body)
        filterbar.pack(fill="x", pady=(0, 8))
        keyword = tk.StringVar()
        status = tk.StringVar(value="All")
        priority = tk.StringVar(value="All")
        extras = {"category": "", "customer": "", "technician": "", "start": "", "end": ""}
        ttk.Label(filterbar, text="Search").pack(side="left", padx=(0, 6))
        ttk.Entry(filterbar, textvariable=keyword, width=20).pack(side="left", padx=(0, 8))
        for label, var, values in [("Status", status, STATUSES), ("Priority", priority, PRIORITIES)]:
            ttk.Label(filterbar, text=label).pack(side="left", padx=(0, 4))
            ttk.Combobox(filterbar, textvariable=var, values=("All",)+values, state="readonly", width=12).pack(side="left", padx=(0, 8))
        filter_actions = ttk.Frame(self.body)
        filter_actions.pack(fill="x", pady=(0, 5))
        self.button(filter_actions, "More filters", lambda: advanced())
        self.button(filter_actions, "Clear", lambda: clear())
        count = ttk.Label(self.body, style="Muted.TLabel")
        count.pack(anchor="w")
        table = Table(self.body, TICKET_COLUMNS)
        table.pack(fill="both", expand=True)
        def selected():
            return table.selected()["TicketID"]
        def refresh(*_):
            q = keyword.get().casefold().strip()
            rows = []
            for t in ticket_rows(self.store.data):
                if status.get() != "All" and t["status"] != status.get(): continue
                if priority.get() != "All" and t["priority"] != priority.get(): continue
                cust = f"{t['CustID']} {t['customer']}".casefold()
                tech = f"{t.get('TechID', '')} {t['technician']}".casefold()
                if q not in f"{t['TicketID']} {t['issueDescription']} {cust} {tech}".casefold(): continue
                if extras["category"] and extras["category"].casefold() != t["category"].casefold(): continue
                if extras["customer"].casefold() not in cust or extras["technician"].casefold() not in tech: continue
                created = t["created"]
                if (extras["start"] or extras["end"]) and (not valid_date(created) or
                        extras["start"] and created < extras["start"] or extras["end"] and created > extras["end"]): continue
                rows.append(t)
            table.fill(rows)
            count.configure(text=f"{len(rows)} ticket(s)  |  Double-click a ticket to view its history.")
        def advanced():
            def validate(vals):
                vals = {k: v.strip() for k, v in vals.items()}
                for key in ("start", "end"):
                    if vals[key]:
                        checked_date(vals[key])
                if vals["start"] and vals["end"] and vals["start"] > vals["end"]:
                    raise UserError("Start date must not be after end date.")
                return vals
            result = Form(self.root, "Advanced ticket filters", [
                field(k, label, extras[k]) for k, label in (("category", "Category"), ("customer", "Customer name or ID"),
                    ("technician", "Technician name or ID"), ("start", "Created from (YYYY-MM-DD)"), ("end", "Created to (YYYY-MM-DD)"))],
                submit=validate, button="Apply", note="Leave any field blank to include all values.").result
            if result is not None:
                extras.update(result)
                refresh()
        def clear():
            extras.update({k: "" for k in extras})
            keyword.set("")
            status.set("All")
            priority.set("All")
            refresh()
        for var in (keyword, status, priority):
            var.trace_add("write", refresh)
        table.tree.bind("<Double-1>", lambda e: self.safe(lambda: self.ticket_detail(selected())))
        refresh()

    def edit_ticket(self, identity=None):
        t = self.store.get("tickets", identity) if identity else {}
        if identity and t["status"] not in ACTIVE:
            raise UserError("Reopen a completed ticket before editing.")
        fields = []
        if not identity:
            mapping, default = self.choices("customers")
            fields.append(field("customer", "Customer", default, list(mapping)))
        fields += [field("issueDescription", "Issue description", t.get("issueDescription", ""), "text"),
                   field("priority", "Priority", t.get("priority", "Medium"), PRIORITIES),
                   field("category", "Category", t.get("category", "Other"), list(dict.fromkeys(CATEGORIES+(t.get("category", "Other"),))))]
        def submit(vals):
            if not identity:
                vals["CustID"] = mapping[vals["customer"]]
            return self.store.ticket(vals, identity)
        self.form_action("Edit ticket" if identity else "Create ticket", fields, submit)

    def assign(self, identity):
        t = self.store.get("tickets", identity)
        if t["status"] not in ACTIVE:
            raise UserError("Only active tickets can be assigned.")
        mapping, default = self.choices("technicians", t.get("TechID"))
        self.form_action(f"Assign {identity}", [field("tech", "Technician", default, list(mapping))],
                         lambda vals: self.store.assign(identity, mapping[vals["tech"]]))

    def transition(self, identity, action):
        t = self.store.get("tickets", identity)
        if action == "reopen":
            if t["status"] not in ("Resolved", "Closed"):
                raise UserError("Only resolved or closed tickets can be reopened.")
            self.form_action(f"Reopen {identity}", [field("reason", "Reason", "", "text")],
                             lambda vals: self.store.transition(identity, action, vals["reason"]))
        elif action != "close" or self.confirm(f"Close {identity}?"):
            self.action(f"{action.title()} ticket", lambda: self.store.transition(identity, action))

    def add_work(self, identity, resolution=False):
        t = self.store.get("tickets", identity)
        if t["status"] not in ACTIVE or resolution and t["status"] not in ("Assigned", "In Progress"):
            raise UserError("Ticket must be active; assign it before resolving.")
        mapping, default = self.choices("technicians", t.get("TechID"))
        self.form_action(("Resolve " if resolution else "Add work log for ")+identity,
                         [field("tech", "Technician", default, list(mapping)),
                          field("description", "Resolution" if resolution else "Work performed", "", "text"),
                          field("date", "Work date (YYYY-MM-DD)", date.today().isoformat())],
                         lambda vals: self.store.work_log(identity, dict(vals, TechID=mapping[vals["tech"]]), resolution))

    def ticket_detail(self, identity):
        t = self.store.get("tickets", identity)
        data = self.store.data
        lines = [f"Customer: {name_of(data, 'customers', t['CustID'])} ({t['CustID']})",
                 f"Technician: {name_of(data, 'technicians', t.get('TechID'))} ({t.get('TechID') or 'Unassigned'})",
                 f"Priority: {t['priority']}  |  Status: {t['status']}  |  Category: {t['category']}",
                 "", "ISSUE", t["issueDescription"], "", "TIMELINE (UTC)"]
        for label, k in (("Created", "created_at"), ("First recorded response", "first_response_at"),
                         ("Resolved", "resolved_at"), ("Closed", "closed_at")):
            lines.append(f"{label}: {t[k] or 'Unknown/not yet recorded'}")
        if t.get("legacy_reported_date"):
            lines.append("Original reported date: "+t["legacy_reported_date"])
        lines.extend(["", f"Response SLA: {sla_state(t, 'response')}  |  Resolution SLA: {sla_state(t, 'resolution')}"])
        if t["sla"]:
            lines.append(f"Targets: {t['sla']['response_hours']}h response / {t['sla']['resolution_hours']}h resolution")
        lines.extend(["", "ACTIVITY HISTORY"])
        lines.extend(f"{e.get('at','?')} | {e.get('by','?')} | {e.get('event','?')}" for e in t["history"])
        lines.extend(["", "WORK LOGS & RESOLUTIONS"])
        for log in data["work_logs"]:
            if log["TicketID"].casefold() == identity.casefold():
                lines.append(f"{log['date']} | {log['TechID']} | {'Resolution' if 'resolutionDescription' in log else 'Work'}: {log.get('resolutionDescription', log.get('workDescription'))}")
        show_text(self.root, f"Ticket {identity}", "\n".join(lines))

    def legacy(self):
        rows = {f"{i+1}. {r['ID']} | {r['Date of Ticket']} | {r['Problem Description'][:60]}": i
                for i, r in enumerate(self.store.data["helpdesk"]) if not r.get("migrated_ticket_id")}
        if not rows:
            raise UserError("No unlinked legacy helpdesk records.")
        mapping, default = self.choices("customers")
        self.form_action("Link legacy record", [
            field("record", "Legacy record", next(iter(rows)), list(rows)),
            field("customer", "Customer", default, list(mapping)),
            field("priority", "Priority", "Medium", PRIORITIES),
            field("category", "Category", "Other", CATEGORIES)],
            lambda vals: self.store.link_legacy(rows[vals["record"]], dict(vals, CustID=mapping[vals["customer"]])),
            note="The original record is retained. Historical creation time remains unknown.", button="Link")

    def email(self, identity, optional=False):
        if not self.store.allowed("write"):
            raise UserError("You do not have permission to send email.")
        settings = smtp_settings()
        if not settings:
            if optional:
                return
            raise UserError("SMTP is disabled. Enable and configure it through Administration.")
        if optional and not self.confirm(f"{identity} has been saved. Would you like to preview a customer status email?"):
            return
        recipient, subject, body = self.store.email_preview(identity)
        if not self.confirm(f"To: {recipient}\nSubject: {subject}\n\n{body}\nSend this email?"):
            self.status.set("Email cancelled. Ticket changes remain saved.")
            return
        # Only this worker accesses the SMTP credentials. Tkinter is accessed on
        # the main thread; a modal dialog prevents other writes during delivery.
        self.busy = True
        window = tk.Toplevel(self.root)
        window.title("Sending email")
        window.transient(self.root)
        window.resizable(False, False)
        window.protocol("WM_DELETE_WINDOW", lambda: None)
        ttk.Label(window, text="Contacting SMTP server…", padding=20).pack()
        progress = ttk.Progressbar(window, mode="indeterminate", length=260)
        progress.pack(padx=20, pady=(0, 20))
        progress.start(12)
        window.grab_set()
        results = queue.Queue()
        def worker():
            try:
                config = smtp_config(settings)
                send_email(config, recipient, subject, body)
                results.put(None)
            except (UserError, OSError, ValueError) as exc:
                results.put(str(exc))
            except Exception:
                results.put("Email delivery could not be confirmed. Check your SMTP settings.")
        def poll():
            try:
                error = results.get_nowait()
            except queue.Empty:
                self.root.after(100, poll)
                return
            progress.stop()
            window.destroy()
            self.busy = False
            if error:
                self.status.set("Email not confirmed. Ticket changes remain saved.")
                messagebox.showerror("Email not confirmed", error, parent=self.root)
            else:
                try:
                    self.done(self.store.commit("Customer ticket email", lambda: self.store.record_email(identity)))
                    messagebox.showinfo("Email accepted", "SMTP server accepted the email. This does not guarantee delivery.", parent=self.root)
                except (UserError, DataError, OSError) as exc:
                    self.status.set("SMTP accepted the email, but activity could not be saved.")
                    messagebox.showwarning("Email accepted", f"SMTP accepted the email, but activity logging failed: {exc}", parent=self.root)
        threading.Thread(target=worker, daemon=True).start()
        self.root.after(100, poll)


    def logs(self):
        bar = self.toolbar()
        self.button(bar, "Add work log", lambda: choose_ticket(), "write", True)
        self.button(bar, "View ticket details", lambda: self.ticket_detail(table.selected()["TicketID"]))
        self.button(bar, "View entry", lambda: detail(table.selected()))
        filters = ttk.Frame(self.body)
        filters.pack(fill="x", pady=(0, 8))
        kind = tk.StringVar(value="All")
        ticket_filter = tk.StringVar(value="All")
        ttk.Label(filters, text="Ticket").pack(side="left", padx=(0, 6))
        ttk.Combobox(filters, textvariable=ticket_filter, values=["All"]+[t["TicketID"] for t in self.store.data["tickets"]],
                     state="readonly", width=18).pack(side="left", padx=(0, 12))
        ttk.Label(filters, text="Type").pack(side="left", padx=(0, 6))
        ttk.Combobox(filters, textvariable=kind, values=["All", "Work", "Resolution"], state="readonly", width=16).pack(side="left")
        columns = [("TicketID", "Ticket", 125), ("technician", "Technician", 200), ("date", "Date", 115),
                   ("kind", "Type", 100), ("description", "Description", 410), ("recorded_by", "Recorded by", 130)]
        table = Table(self.body, columns)
        table.pack(fill="both", expand=True)
        def refresh(*_):
            rows = [dict(log, kind="Resolution" if "resolutionDescription" in log else "Work",
                         description=log.get("resolutionDescription", log.get("workDescription")),
                         technician=name_of(self.store.data, "technicians", log["TechID"]))
                    for log in self.store.data["work_logs"]]
            table.fill([r for r in rows if (kind.get() == "All" or kind.get() == r["kind"])
                        and (ticket_filter.get() == "All" or ticket_filter.get() == r["TicketID"])])
        def detail(r):
            show_text(self.root, f"{r['kind']} log: {r['TicketID']}",
                      "\n".join(f"{label}: {r.get(k, '')}" for k, label, _ in columns)
                      + f"\nTechnician ID: {r['TechID']}\nRecorded UTC: {r.get('recorded_at', 'Unknown')}")
        def choose_ticket():
            rows = {f"{t['TicketID']} | {t['status']} | {t['issueDescription'][:65]}": t["TicketID"]
                    for t in self.store.data["tickets"] if t["status"] in ACTIVE}
            if not rows:
                raise UserError("No active tickets. Create or reopen a ticket first.")
            result = Form(self.root, "Choose ticket", [field("ticket", "Ticket", next(iter(rows)), list(rows))],
                          button="Continue").result
            if result:
                self.add_work(rows[result["ticket"]])
        for var in (kind, ticket_filter):
            var.trace_add("write", refresh)
        refresh()
        table.tree.bind("<Double-1>", lambda e: self.safe(lambda: detail(table.selected())))

    def assets(self, collection):
        columns = [("ID", "Asset ID", 130), ("Name", "Name", 230), ("Description", "Description", 430),
                   ("Date Added", "Date added", 130)]
        bar = self.toolbar()
        self.button(bar, "Add asset", lambda: edit(None), "write", True)
        self.button(bar, "Edit selected", lambda: edit(table.selected()), "write")
        self.button(bar, "Remove selected", lambda: delete(table.selected()), "admin")
        table = self.filtered_table(columns, lambda: self.store.data[collection],
                  lambda r: show_text(self.root, r["ID"], "\n\n".join(f"{label}: {r.get(k,'')}" for k,label,_ in columns)))
        def edit(record):
            record = record or {}
            self.form_action("Edit asset" if record else "Add asset", [
                field("Name", "Name", record.get("Name", "")),
                field("Description", "Description", record.get("Description", ""), "text"),
                field("Date Added", "Date added (YYYY-MM-DD)", record.get("Date Added", date.today().isoformat()))],
                lambda vals: self.store.asset(collection, vals, record.get("ID")))
        def delete(record):
            if self.confirm(f"Remove {record['ID']} – {record['Name']}?"):
                self.action("Remove asset", lambda: self.store.delete_asset(collection, record["ID"]), "admin")

    def maintenance(self):
        columns = [("ID", "Maintenance ID", 140), ("Date of Maintenance", "Due date", 120),
                   ("display_status", "Status", 160), ("Scheduled Maintenance", "Description", 420),
                   ("completed_at", "Completed (UTC)", 200)]
        bar = self.toolbar()
        self.button(bar, "Schedule maintenance", lambda: edit(None), "write", True)
        self.button(bar, "Edit selected", lambda: edit(table.selected()), "write")
        self.button(bar, "Mark completed", lambda: complete(table.selected()), "write")
        self.button(bar, "Details", lambda: detail(table.selected()))
        def rows():
            items = sorted(self.store.data["scheduled_maintenance"], key=lambda r: (r["status"]=="Completed", r["Date of Maintenance"]))
            return [dict(r, display_status="Scheduled (overdue)" if r["status"] == "Scheduled" and
                         valid_date(r["Date of Maintenance"]) and r["Date of Maintenance"] < date.today().isoformat()
                         else r["status"]) for r in items]
        def detail(r):
            show_text(self.root, f"Maintenance {r['ID']}", "\n\n".join(f"{label}: {r.get(k,'')}" for k,label,_ in columns)
                      + f"\n\nCompleted by: {r.get('completed_by','')}\nCompletion notes: {r.get('completion_notes','')}")
        table = self.filtered_table(columns, rows, detail)
        def edit(r):
            r = r or {}
            if r.get("status") == "Completed":
                raise UserError("Completed maintenance history cannot be edited.")
            self.form_action("Schedule maintenance" if not r else "Edit maintenance", [
                field("Scheduled Maintenance", "Description", r.get("Scheduled Maintenance", ""), "text"),
                field("Date of Maintenance", "Due date (YYYY-MM-DD)", r.get("Date of Maintenance", date.today().isoformat()))],
                lambda vals: self.store.maintenance(vals, r.get("ID")))
        def complete(r):
            if r["status"] == "Completed":
                raise UserError("This task is already complete.")
            self.form_action(f"Complete {r['ID']}", [field("notes", "Completion notes (optional)", "", "text")],
                             lambda vals: self.store.complete(r["ID"], vals["notes"]), button="Complete")

    def reports(self):
        bar = self.toolbar()
        options = ("Ticket workload and response", "Resolution report", "Technician activity", "SLA report")
        report = tk.StringVar(value=options[0])
        ttk.Combobox(bar, textvariable=report, values=options, state="readonly", width=30).pack(side="left", padx=(0, 12))
        self.button(bar, "Export to CSV", lambda: export(), accent=True)
        self.button(bar, "View selected row", lambda: detail())
        summary = ttk.Label(self.body, wraplength=900, style="Muted.TLabel")
        summary.pack(anchor="w", pady=(0, 10))
        holder = ttk.Frame(self.body)
        holder.pack(fill="both", expand=True)
        current = {}
        def refresh(*_):
            fields, rows, desc = report_data(self.store.data, report.get())
            current.update(fields=fields, rows=rows)
            summary.configure(text=desc)
            for child in holder.winfo_children():
                child.destroy()
            table = Table(holder, [(f, f, max(115, min(300, len(f)*10+20))) for f in fields])
            table.pack(fill="both", expand=True)
            table.fill(rows)
            current["table"] = table
            table.tree.bind("<Double-1>", lambda e: self.safe(detail))
        def detail():
            row = current["table"].selected()
            show_text(self.root, report.get(), "\n\n".join(f"{k}: {row.get(k) if row.get(k) is not None else ''}" for k in current["fields"]))
        def export():
            if not current["rows"]:
                raise UserError("There are no rows to export.")
            suggested = report.get().lower().replace(" ", "_")+".csv"
            path = filedialog.asksaveasfilename(parent=self.root, title="Export CSV", initialfile=suggested,
                                                defaultextension=".csv", filetypes=[("CSV files", "*.csv")])
            if path:
                dest = export_csv(path, current["fields"], current["rows"])
                self.status.set(f"Exported: {dest}")
                messagebox.showinfo("Export complete", f"Saved {dest}", parent=self.root)
        report.trace_add("write", refresh)
        refresh()

    def admin(self):
        store = self.store
        ttk.Label(self.body, text=f"Signed in as {store.actor} ({store.role})", style="Muted.TLabel").pack(anchor="w", pady=(0, 8))
        bar = self.toolbar()
        if store.data["users"]:
            self.button(bar, "Change own password", self.change_password, "self")
        if not store.allowed("admin"):
            ttk.Label(self.body, text="Administrator settings are restricted to administrator accounts.").pack(anchor="w", pady=10)
            return
        self.button(bar, "Configure SLA", self.sla_settings, "admin")
        self.button(bar, "SMTP settings", self.configure_smtp, "admin")
        self.button(bar, "Manual backup", self.backup, "admin")
        self.button(bar, "Restore backup", self.restore, "admin")
        self.button(bar, "Audit history", self.audit, "admin")
        ttk.Label(self.body, text="User accounts", font=("TkDefaultFont", 12, "bold")).pack(anchor="w", pady=(10, 6))
        if not store.data["users"]:
            ttk.Label(self.body, text="Local mode: no application login is configured. Create an administrator to enable login protection.",
                      wraplength=900, style="Muted.TLabel").pack(anchor="w", pady=(0, 8))
        bar = self.toolbar()
        self.button(bar, "Add user" if store.data["users"] else "Create administrator", self.add_user, "admin", True)
        self.button(bar, "Manage account", lambda: self.manage_user(table.selected()["username"]), "admin")
        table = Table(self.body, [("username", "Username", 240), ("role", "Role", 160), ("state", "Status", 160)])
        table.pack(fill="both", expand=True)
        # Never put password hashes into a table, detail dialog or export.
        table.fill([{"username": u["username"], "role": u["role"], "state": "Enabled" if u["enabled"] else "Disabled"}
                    for u in store.data["users"]])
        ttk.Label(self.body, text="Email: SMTP settings are shared by the CLI and GUI in a local configuration file. "
                    "Passwords are retrieved from the keyring or environment; never saved in the configuration.",
                    wraplength=870, style="Muted.TLabel").pack(anchor="w", pady=(10, 0))

    def configure_smtp(self):
        if not self.store.allowed("admin"):
            raise UserError("Administrator access required.")
        current = local_smtp_settings()
        fields = [
            field("enabled", "Email notifications", "Enabled" if current["enabled"] else "Disabled", ("Enabled", "Disabled")),
            field("host", "SMTP hostname", current["host"]),
            field("mode", "Encryption", current["mode"], ("starttls", "ssl")),
            field("port", "Port (blank = automatic)", current["port"]),
            field("sender", "Sender email", current["sender"]),
            field("username", "SMTP username", current["username"]),
            field("password_source", "Password source", current["password_source"], ("keyring", "environment", "none")),
        ]
        def submit(vals):
            vals["enabled"] = vals["enabled"] == "Enabled"
            return save_smtp_settings(vals)
        result = Form(self.root, "SMTP settings", fields, submit=submit,
                      note="Shared with the CLI. Environment variables override local values. "
                           "Leave the username blank for authentication 'none'. Set the password in "
                           "the Linux keyring or environment; it is not saved here.").result
        if result:
            self.status.set(result)

    def add_user(self):
        first = not self.store.data["users"]
        self.form_action("Create administrator" if first else "Create user", [
            field("username", "Username"), field("role", "Role", "admin" if first else "operator", ("admin",) if first else ROLES),
            field("password", "Password", "", "password"), field("confirm", "Confirm password", "", "password")],
            self.store.new_user, "admin",
            note="Use at least 12 characters. Creating the first administrator enables login protection for future sessions." if first
            else "Use at least 12 characters.")

    def manage_user(self, username):
        user = self.store.user(username)
        if username.casefold() == self.store.actor.casefold():
            raise UserError("Use Change own password for your own account.")
        result = Form(self.root, f"Manage {username}", [field("action", "Action", "Change role",
                      ("Change role", "Enable", "Disable", "Reset password"))], button="Continue").result
        if not result:
            return
        action = result["action"]
        if action == "Change role":
            self.form_action(f"Change role: {username}", [field("role", "Role", user["role"], ROLES)],
                lambda vals: self.store.manage_user(username, action, vals), "admin")
        elif action == "Reset password":
            self.form_action(f"Reset password: {username}", [field("password", "New password", "", "password"),
                field("confirm", "Confirm password", "", "password")],
                lambda vals: self.store.manage_user(username, action, vals), "admin")
        elif self.confirm(f"{action} account {username}?"):
            self.action("Manage user", lambda: self.store.manage_user(username, action, {}), "admin")

    def change_password(self):
        self.form_action("Change own password", [field("current", "Current password", "", "password"),
            field("password", "New password", "", "password"), field("confirm", "Confirm password", "", "password")],
            self.store.change_password, "self", note="Use at least 12 characters.")

    def sla_settings(self):
        result = Form(self.root, "Choose SLA priority", [field("priority", "Priority", "Medium", PRIORITIES)],
                      button="Continue").result
        if result:
            p = result["priority"]
            target = self.store.data["settings"]["sla"][p]
            self.form_action(f"{p} SLA targets", [field("response_hours", "Response hours", target["response_hours"]),
                field("resolution_hours", "Resolution hours", target["resolution_hours"])],
                lambda vals: self.store.configure_sla(p, vals), "admin",
                note="Elapsed hours (including weekends and holidays). Changes apply to new tickets and tickets whose priority changes.")

    def backup(self):
        if not self.store.allowed("admin"):
            raise UserError("Administrator access required.")
        dest = make_backup(self.store.path)
        self.status.set(f"Backup saved: {dest}")
        messagebox.showinfo("Backup complete", str(dest), parent=self.root)

    def restore(self):
        folder = backup_dir(self.store.path)
        files = {p.name: p for p in sorted(folder.glob("*.json"), reverse=True)} if folder.exists() else {}
        if not files:
            raise UserError("No backups are available.")
        result = Form(self.root, "Restore backup", [field("backup", "Backup file", next(iter(files)), list(files))],
                      note="Restoring replaces helpdesk records and SLA settings. Current users, audit history and highest issued IDs are kept. The current data is backed up first.",
                      button="Continue").result
        if result and self.confirm(f"Restore {result['backup']}?"):
            path = files[result["backup"]]
            if not path.is_file():
                raise UserError("The selected backup no longer exists.")
            self.action("Restore previous backup", lambda: self.store.restore(path), "admin")

    def audit(self):
        if not self.store.allowed("admin"):
            raise UserError("Administrator access required.")
        records = list(reversed(self.store.data["audit_log"]))
        show_text(self.root, "Audit history", "\n\n".join(
            f"{r.get('at', '?')}  |  {r.get('by', '?')}\n{r.get('action', '?')}: {r.get('detail', '?')}"
            for r in records) or "No audit entries.")


def main(argv=None):
    parser = argparse.ArgumentParser(description="IT Helpdesk and Ticket Management System (Tkinter)")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--data-file", type=Path, default=DATA_FILE,
                        help="Alternate JSON file; default is TicketManagement.json beside this script")
    args = parser.parse_args(argv)
    path = args.data_file.expanduser().resolve()
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"Unable to open Tkinter: {exc}", file=sys.stderr)
        return 1
    root.withdraw()
    try:
        with session_lock(path):
            store = Store(path)
            app = App(root, store)
            if root.winfo_exists():
                root.mainloop()
    except tk.TclError as exc:
        # A cancelled login destroys the root before mainloop starts.
        if "application has been destroyed" not in str(exc):
            print(f"GUI error: {exc}", file=sys.stderr)
            return 1
    except (DataError, OSError) as exc:
        messagebox.showerror("Helpdesk could not open", str(exc), parent=root)
        root.destroy()
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
