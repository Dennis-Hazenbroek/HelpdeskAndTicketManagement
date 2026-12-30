#! /usr/bin/env python3
"""Single-user CLI helpdesk, with version-compatible JSON storage."""
import argparse
import copy
import csv
import getpass
import hashlib
import hmac
import ipaddress
import subprocess
import json
import os
import re
import secrets
import smtplib
import ssl
import statistics
import sys
import tempfile
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

VERSION = "1.1.0-rc2"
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


def required(prompt, default=None):
    label = f"{prompt} [{default}]: " if default is not None else f"{prompt}: "
    while True:
        value = input(label).strip()
        if value:
            return value
        if default is not None:
            return default
        print("Please enter a value. Ctrl+C cancels this action.")


def select_option(prompt, choices, default=None):
    print(f"{prompt}:")
    for i, option in enumerate(choices, 1):
        print(f"  {i}. {option}")
    while True:
        value = input(f"Select [{default}]: " if default else "Select: ").strip()
        if not value and default:
            return default
        if value.isdigit() and 1 <= int(value) <= len(choices):
            return choices[int(value) - 1]
        for choice in choices:
            if value.casefold() == choice.casefold():
                return choice
        print("Invalid selection.")


def confirm(prompt):
    return input(prompt + " [y/N]: ").strip().casefold() in ("y", "yes")


def ask_date(prompt, default=None):
    while True:
        value = required(prompt + " (YYYY-MM-DD)", default)
        if valid_date(value):
            return value
        print("Enter a valid calendar date.")


def phone_valid(value):
    return bool(re.fullmatch(r"\+?[0-9 ()-]+", value)) and 7 <= sum(c.isdigit() for c in value) <= 15


def email_valid(value):
    # Basic format check only, not deliverability or complete RFC validation.
    return len(value) <= 254 and bool(re.fullmatch(r"[^\s@<>;,]+@[^\s@<>;,]+\.[^\s@<>;,.]+", value))


def validated(prompt, validator, message, default=None):
    while True:
        value = required(prompt, default)
        # Permit keeping an older value that does not meet new validation rules.
        if value == default or validator(value):
            return value
        print(message)


def pause():
    input("\nPress Enter to continue...")


def display_rows(rows, formatter, page_size=10):
    if not rows:
        print("No matching records.")
        return
    print(f"{len(rows)} record(s)")
    for start in range(0, len(rows), page_size):
        for row in rows[start:start + page_size]:
            print(formatter(row))
        if start + page_size < len(rows):
            if input(f"Showing {start + page_size}/{len(rows)}. Enter for more, q to stop: ").strip().lower() == "q":
                break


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


def ask_password():
    while True:
        first = getpass.getpass("New password (minimum 12 characters): ")
        if len(first) < 12:
            print("Use at least 12 characters.")
            continue
        if first == getpass.getpass("Confirm password: "):
            return first
        print("Passwords did not match.")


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


class Helpdesk:
    def __init__(self, path, data=None):
        self.path = Path(path)
        self.data = load_data(path) if data is None else normalise_data(data)
        self.actor = "local"
        self.role = "admin"

    @property
    def authenticated(self):
        return bool(self.data["users"])

    def login(self):
        if not self.authenticated:
            print("Local mode: no application login configured. See Administration.")
            return True
        for _ in range(3):
            name = input("Username: ").strip()
            password = getpass.getpass("Password: ")
            user = self.find_user(name)
            if user and user["enabled"] and verify_password(user, password):
                self.actor, self.role = user["username"], user["role"]
                return True
            print("Login failed.")
        return False

    def find_user(self, name):
        return next((u for u in self.data["users"] if u["username"].casefold() == name.casefold()), None)

    def audit(self, action, detail):
        self.data["audit_log"].append({
            "at": timestamp(), "by": self.actor, "action": action, "detail": detail,
        })

    def save(self):
        save_data(self.data, self.path)

    def run_action(self, action, handler, access="read"):
        """Rollback in-memory edits if validation, cancellation or storage fails."""
        if (access == "write" and self.role == "viewer") or (access == "admin" and self.role != "admin"):
            print("You do not have permission for this action.")
            return
        snapshot = copy.deepcopy(self.data)
        actor, role = self.actor, self.role
        notification = None
        try:
            result = handler()
            if isinstance(result, tuple):
                message, notification = result
            else:
                message = result
            if self.data != snapshot:
                if access == "read":
                    raise UserError("Read-only action attempted to modify data.")
                self.audit(action, message or "Updated records")
                self.save()
        except (UserError, DataError, OSError) as exc:
            self.data, self.actor, self.role = snapshot, actor, role
            print(f"Error: {exc}")
            return
        except (KeyboardInterrupt, EOFError) as exc:
            # Reload in case an interrupt arrived just after an atomic replacement.
            self.actor, self.role = actor, role
            try:
                self.data = load_data(self.path)
            except DataError:
                self.data = snapshot
                print("Unable to reload saved data. Restart the program before continuing.")
                raise EOFError from exc
            print("\nAction interrupted. Saved records reloaded.")
            if isinstance(exc, EOFError):
                raise
            return
        if message:
            print(message)
        if notification:
            # The record is committed before any optional network side effect.
            ticket = find(self.data, "tickets", notification)
            try:
                if smtp_settings():
                    self.run_action("Customer ticket email", lambda: self.notify(ticket), "write")
            except (UserError, DataError, OSError, KeyboardInterrupt) as exc:
                print(f"Ticket changes remain saved. Email not confirmed: {exc}")

    def menu(self, heading, options, root=False):
        # Each option is (label, function, access); forbidden options are hidden.
        while True:
            visible = [(label, func, access) for label, func, access in options
                       if access in ("read", "self") or self.role in (("admin",) if access == "admin" else ("admin", "operator"))]
            header = f"Main Menu | {self.actor} ({self.role})" if root else heading
            print(f"\n{'=' * 10} {header} {'=' * 10}")
            if root:
                self.dashboard(compact=True)
            for i, (label, _, _) in enumerate(visible, 1):
                print(f"{i:2}. {label}")
            print(" 0. Exit" if root else " 0. Back")
            try:
                choice = input("Enter your choice: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return
            if choice == "0":
                return
            if not choice.isdigit() or not 1 <= int(choice) <= len(visible):
                print("Invalid choice. Please select a menu number.")
                continue
            label, handler, access = visible[int(choice) - 1]
            if getattr(handler, "_submenu", False):
                handler()
                continue
            self.run_action(label, handler, access)
            try:
                pause()
            except (KeyboardInterrupt, EOFError):
                return

    def submenu(self, title, options):
        def open_menu():
            self.menu(title, options)
        open_menu._submenu = True
        return open_menu

    def pick(self, collection, prompt="Enter ID (? to list)"):
        while True:
            value = required(prompt)
            if value == "?":
                if collection in ("customers", "technicians"):
                    display_rows(self.data[collection], lambda r: self.person_line(collection, r))
                elif collection == "tickets":
                    display_rows(self.data[collection], self.ticket_line)
                elif collection == "scheduled_maintenance":
                    display_rows(self.data[collection], self.maintenance_line)
                else:
                    display_rows(self.data[collection], self.asset_line)
                continue
            record = find(self.data, collection, value)
            if record is None:
                raise UserError("Record not found (use its exact ID if similar IDs exist).")
            return record

    def person_line(self, collection, row):
        identity = ID_FIELDS[collection][0]
        phone = "phone" if collection == "customers" else "phoneNumber"
        return f"{row[identity]} | {row['firstName']} {row['lastName']} | {row[phone]} | {row['email']}"

    def list_people(self, collection):
        display_rows(self.data[collection], lambda r: self.person_line(collection, r))

    def add_person(self, collection):
        first, last = required("First name"), required("Last name")
        phone = validated("Telephone", phone_valid, "Enter 7–15 digits; +, spaces, parentheses and hyphens are allowed.")
        email = validated("Email", email_valid, "Enter a valid email address.")
        field = ID_FIELDS[collection][0]
        identity = next_id(self.data, collection)
        self.data[collection].append({
            field: identity, "firstName": first, "lastName": last,
            "phone" if collection == "customers" else "phoneNumber": phone, "email": email,
        })
        return f"Added {first} {last} ({identity})."

    def edit_person(self, collection):
        record = self.pick(collection)
        print(self.person_line(collection, record))
        phone_field = "phone" if collection == "customers" else "phoneNumber"
        record["firstName"] = required("First name", record["firstName"])
        record["lastName"] = required("Last name", record["lastName"])
        record[phone_field] = validated("Telephone", phone_valid, "Invalid telephone format.", record[phone_field])
        record["email"] = validated("Email", email_valid, "Invalid email format.", record["email"])
        return f"Updated {record[ID_FIELDS[collection][0]]}."

    def delete_person(self, collection):
        record = self.pick(collection)
        key = ID_FIELDS[collection][0]
        identity = record[key]
        references = self.data["tickets"] + (self.data["work_logs"] if collection == "technicians" else [])
        if any(str(r.get(key, "")).casefold() == identity.casefold() for r in references):
            raise UserError("Cannot delete a record referenced by a ticket or work log.")
        if confirm(f"Delete {self.person_line(collection, record)}?"):
            self.data[collection].remove(record)
            return f"Deleted {identity}."
        return "Cancelled."

    def people_menu(self, collection, title):
        return self.submenu(title, [
            ("List records", lambda: self.list_people(collection), "read"),
            ("Add record", lambda: self.add_person(collection), "write"),
            ("Update record", lambda: self.edit_person(collection), "write"),
            ("Delete record", lambda: self.delete_person(collection), "admin"),
        ])

    def ticket_line(self, ticket):
        customer = name_of(self.data, "customers", ticket["CustID"])
        technician = name_of(self.data, "technicians", ticket.get("TechID"))
        snippet = ticket["issueDescription"].replace("\n", " ")
        if len(snippet) > 70:
            snippet = snippet[:67] + "..."
        return (f"{ticket['TicketID']} | {ticket['priority']} | {ticket['status']} | {ticket['category']}\n"
                f"  {customer} / {technician} — {snippet}")

    def ticket_detail(self):
        ticket = self.pick("tickets", "Ticket ID (? to list)")
        print(self.ticket_line(ticket))
        print("Issue:", ticket["issueDescription"])
        print("Customer ID:", ticket["CustID"], "| Technician ID:", ticket.get("TechID") or "Unassigned")
        for label, field in (("Created (UTC)", "created_at"), ("First recorded response (UTC)", "first_response_at"),
                             ("Resolved (UTC)", "resolved_at"), ("Closed (UTC)", "closed_at")):
            print(f"{label}: {ticket.get(field) or 'Unknown/not yet recorded'}")
        if ticket.get("legacy_reported_date"):
            print("Original reported date:", ticket["legacy_reported_date"])
        print("Response SLA:", sla_state(ticket, "response"), "| Resolution SLA:", sla_state(ticket, "resolution"))
        if ticket["sla"]:
            print("Target hours:", ticket["sla"]["response_hours"], "response /", ticket["sla"]["resolution_hours"], "resolution")
        print("\nActivity history:")
        display_rows(ticket["history"], lambda r: f"{r.get('at', '?')} | {r.get('by', '?')} | {r.get('event', '?')}")
        print("\nWork logs and resolutions:")
        self.show_logs(ticket["TicketID"])

    def add_ticket(self):
        if not self.data["customers"]:
            raise UserError("Add a customer first.")
        customer = self.pick("customers", "Customer ID (? to list)")
        description = required("Describe the issue")
        priority = select_option("Priority", PRIORITIES, "Medium")
        category = select_option("Category", CATEGORIES, "Other")
        ticket = new_ticket(self.data, customer, description, priority, category, self.actor)
        return f"Ticket {ticket['TicketID']} created.", ticket["TicketID"]

    def assign_ticket(self):
        ticket = self.pick("tickets")
        if ticket["status"] not in ACTIVE:
            raise UserError("Only active tickets can be assigned or reassigned. Reopen the ticket first.")
        if not self.data["technicians"]:
            raise UserError("Add a technician first.")
        technician = self.pick("technicians", "Technician ID (? to list)")
        old = ticket.get("TechID", "Unassigned")
        if old == technician["TechID"]:
            return "Ticket is already assigned to that technician."
        ticket["TechID"] = technician["TechID"]
        if ticket["status"] == "Open":
            ticket["status"] = "Assigned"
        ticket_event(ticket, self.actor, f"Assigned: {old} -> {ticket['TechID']}")
        return f"Ticket {ticket['TicketID']} assigned to {ticket['TechID']}.", ticket["TicketID"]

    def edit_ticket(self):
        ticket = self.pick("tickets")
        if ticket["status"] not in ACTIVE:
            raise UserError("Reopen a completed ticket before editing.")
        description = required("Issue description", ticket["issueDescription"])
        priority = select_option("Priority", PRIORITIES, ticket["priority"])
        categories = tuple(dict.fromkeys(CATEGORIES + (ticket["category"],)))
        category = select_option("Category", categories, ticket["category"])
        changes = []
        if description != ticket["issueDescription"]:
            changes.append(f"Issue edited (previous: {ticket['issueDescription']})")
        if priority != ticket["priority"]:
            changes.append(f"Priority: {ticket['priority']} -> {priority}")
            if ticket["sla"] is not None:
                ticket["sla"] = copy.deepcopy(self.data["settings"]["sla"][priority])
                changes.append("SLA targets updated from original creation time")
        if category != ticket["category"]:
            changes.append(f"Category: {ticket['category']} -> {category}")
        ticket.update(issueDescription=description, priority=priority, category=category)
        if changes:
            ticket_event(ticket, self.actor, "; ".join(changes))
        return f"Updated {ticket['TicketID']}." if changes else "No changes."

    def start_ticket(self):
        ticket = self.pick("tickets")
        if ticket["status"] != "Assigned":
            raise UserError("Assign an open ticket before starting work.")
        ticket["status"] = "In Progress"
        ticket_event(ticket, self.actor, "Status: Assigned -> In Progress")
        return f"Ticket {ticket['TicketID']} is now In Progress.", ticket["TicketID"]

    def close_ticket(self):
        ticket = self.pick("tickets")
        if ticket["status"] != "Resolved":
            raise UserError("Only resolved tickets can be closed.")
        if not confirm(f"Close {ticket['TicketID']}?"):
            return "Cancelled."
        ticket.update(status="Closed", closed_at=timestamp())
        ticket_event(ticket, self.actor, "Status: Resolved -> Closed")
        return f"Ticket {ticket['TicketID']} closed.", ticket["TicketID"]

    def reopen_ticket(self):
        ticket = self.pick("tickets")
        if ticket["status"] not in ("Resolved", "Closed"):
            raise UserError("Only resolved or closed tickets can be reopened.")
        reason = required("Reason for reopening")
        old = ticket["status"]
        previous = f"previous resolution={ticket['resolved_at']}, closure={ticket['closed_at']}"
        assigned = ticket.get("TechID") and find(self.data, "technicians", ticket["TechID"])
        ticket.update(status="Assigned" if assigned else "Open", resolved_at=None, closed_at=None)
        if not assigned:
            ticket.pop("TechID", None)
        ticket_event(ticket, self.actor, f"Reopened: {old} -> {ticket['status']}; {reason}; {previous}")
        return f"Ticket {ticket['TicketID']} reopened.", ticket["TicketID"]

    def search_tickets(self):
        print("Leave filters blank to include all values.")
        status = input("Status (Open/Assigned/In Progress/Resolved/Closed): ").strip()
        priority = input("Priority (Low/Medium/High): ").strip()
        category = input("Category: ").strip()
        customer = input("Customer name or ID: ").strip().casefold()
        technician = input("Technician name or ID (or Unassigned): ").strip().casefold()
        start = input("Created from (YYYY-MM-DD): ").strip()
        end = input("Created to (YYYY-MM-DD): ").strip()
        keyword = input("Keyword (ID, issue, customer, technician): ").strip().casefold()
        if status and status.casefold() not in [s.casefold() for s in STATUSES]:
            raise UserError("Unknown status.")
        if priority and priority.casefold() not in [p.casefold() for p in PRIORITIES]:
            raise UserError("Unknown priority.")
        if (start and not valid_date(start)) or (end and not valid_date(end)) or (start and end and start > end):
            raise UserError("Invalid date range.")
        results = []
        for t in self.data["tickets"]:
            cust = f"{t['CustID']} {name_of(self.data, 'customers', t['CustID'])}".casefold()
            tech = f"{t.get('TechID', '')} {name_of(self.data, 'technicians', t.get('TechID'))}".casefold()
            created = t["created_at"][:10] if t["created_at"] else t.get("legacy_reported_date", "")
            if status and t["status"].casefold() != status.casefold():
                continue
            if priority and t["priority"].casefold() != priority.casefold():
                continue
            if category and t["category"].casefold() != category.casefold():
                continue
            if customer not in cust or technician not in tech:
                continue
            if (start or end) and (not valid_date(created) or (start and created < start) or (end and created > end)):
                continue
            if keyword not in f"{t['TicketID']} {t['issueDescription']} {cust} {tech}".casefold():
                continue
            results.append(t)
        display_rows(results, self.ticket_line)

    def add_log(self, resolution=False):
        ticket = self.pick("tickets")
        if ticket["status"] not in ACTIVE:
            raise UserError("Work cannot be added to resolved or closed tickets; reopen first.")
        if resolution and ticket["status"] not in ("Assigned", "In Progress"):
            raise UserError("Assign the ticket before resolving it.")
        if not self.data["technicians"]:
            raise UserError("Add a technician first.")
        default = ticket.get("TechID")
        technician = None
        if default and confirm(f"Use assigned technician {name_of(self.data, 'technicians', default)} ({default})?"):
            technician = find(self.data, "technicians", default)
        if technician is None:
            technician = self.pick("technicians", "Technician ID (? to list)")
        detail = required("Resolution description" if resolution else "Work description")
        work_date = ask_date("Work date", date.today().isoformat())
        at = timestamp()
        self.data["work_logs"].append({
            "TicketID": ticket["TicketID"], "TechID": technician["TechID"],
            "resolutionDescription" if resolution else "workDescription": detail,
            "date": work_date, "recorded_at": at, "recorded_by": self.actor,
        })
        if ticket["first_response_at"] is None:
            ticket["first_response_at"] = at
        if resolution:
            ticket.update(status="Resolved", resolved_at=at)
        ticket_event(ticket, self.actor, ("Resolved" if resolution else "Work recorded") + f" by {technician['TechID']}")
        message = f"{'Resolution' if resolution else 'Work log'} recorded for {ticket['TicketID']}."
        return (message, ticket["TicketID"]) if resolution else message

    def show_logs(self, ticket_id=None, resolutions=False):
        logs = [log for log in self.data["work_logs"]
                if (ticket_id is None or log["TicketID"].casefold() == ticket_id.casefold())
                and (not resolutions or "resolutionDescription" in log)]
        def line(log):
            detail = log.get("resolutionDescription", log.get("workDescription"))
            kind = "Resolution" if "resolutionDescription" in log else "Work"
            return (f"{log['TicketID']} | {name_of(self.data, 'technicians', log['TechID'])} ({log['TechID']})"
                    f" | {log['date']} | {kind}: {detail}")
        display_rows(logs, line)

    def migrate_helpdesk(self):
        rows = [r for r in self.data["helpdesk"] if not r.get("migrated_ticket_id")]
        if not rows:
            return "No unlinked legacy helpdesk records."
        if not self.data["customers"]:
            raise UserError("Add a customer first, then link the legacy record.")
        print("Select the legacy record to link. The original record will be retained.")
        for index, row in enumerate(rows, 1):
            print(f"{index}. {row['ID']} | {row['Date of Ticket']} | {row['Problem Description']}")
        value = required("Record number")
        if not value.isdigit() or not 1 <= int(value) <= len(rows):
            raise UserError("Invalid record number.")
        row = rows[int(value) - 1]
        customer = self.pick("customers", "Customer ID (? to list)")
        priority = select_option("Priority", PRIORITIES, "Medium")
        category = select_option("Category", CATEGORIES, "Other")
        if not confirm("Link this old record to a new ticket? Historical creation time will remain unknown."):
            return "Cancelled."
        ticket = new_ticket(self.data, customer, row["Problem Description"], priority, category, self.actor, legacy=row)
        row["migrated_ticket_id"] = ticket["TicketID"]
        return f"Linked legacy helpdesk record {row['ID']} to {ticket['TicketID']}."

    def dashboard(self, compact=False):
        tickets = self.data["tickets"]
        status = Counter(t["status"] for t in tickets)
        active = [t for t in tickets if t["status"] in ACTIVE]
        high = sum(t["priority"] == "High" for t in active)
        overdue = sum(any(sla_state(t, p) in ("Overdue", "Breached") for p in ("response", "resolution")) for t in active)
        print(f"Active: {len(active)} | High priority: {high} | SLA attention: {overdue} | Resolved: {status['Resolved']}")
        if compact:
            return
        print("\nTicket status")
        for label in STATUSES:
            print(f"  {label:14} {status[label]:4}")
        print("\nActive tickets by priority")
        for p in reversed(PRIORITIES):
            print(f"  {p:14} {sum(t['priority'] == p for t in active):4}")
        today = date.today()
        pending = [r for r in self.data["scheduled_maintenance"] if r["status"] == "Scheduled"]
        upcoming = [r for r in pending if valid_date(r["Date of Maintenance"])
                    and today <= date.fromisoformat(r["Date of Maintenance"]) <= today + timedelta(days=30)]
        late = [r for r in pending if valid_date(r["Date of Maintenance"]) and date.fromisoformat(r["Date of Maintenance"]) < today]
        print(f"\nMaintenance: {len(upcoming)} in next 30 days, {len(late)} overdue.")
        print(f"Customers: {len(self.data['customers'])} | Technicians: {len(self.data['technicians'])}")
        print(f"Hardware: {len(self.data['hardware_inventory'])} | Software: {len(self.data['software_inventory'])}")
        unlinked = sum(not r.get("migrated_ticket_id") for r in self.data["helpdesk"])
        if unlinked:
            print(f"Legacy helpdesk records awaiting customer linkage: {unlinked}. Use Ticket Management.")
        print("\nActive high-priority tickets:")
        display_rows([t for t in active if t["priority"] == "High"], self.ticket_line)

    def asset_line(self, row):
        return f"{row['ID']} | {row['Name']} | {row['Description']} | Added {row['Date Added']}"

    def add_asset(self, collection):
        name = required("Name")
        description = required("Description")
        added = ask_date("Date added", date.today().isoformat())
        identity = next_id(self.data, collection)
        self.data[collection].append({"ID": identity, "Name": name, "Description": description, "Date Added": added})
        return f"Added {name} ({identity})."

    def edit_asset(self, collection):
        row = self.pick(collection)
        row["Name"] = required("Name", row["Name"])
        row["Description"] = required("Description", row["Description"])
        row["Date Added"] = ask_date("Date added", row["Date Added"])
        return f"Updated {row['ID']}."

    def delete_asset(self, collection):
        row = self.pick(collection)
        if confirm(f"Remove {self.asset_line(row)}?"):
            self.data[collection].remove(row)
            return f"Removed {row['ID']}."
        return "Cancelled."

    def asset_menu(self, collection, title):
        return self.submenu(title, [
            ("List inventory", lambda: display_rows(self.data[collection], self.asset_line), "read"),
            ("Add asset", lambda: self.add_asset(collection), "write"),
            ("Edit asset", lambda: self.edit_asset(collection), "write"),
            ("Remove asset", lambda: self.delete_asset(collection), "admin"),
        ])

    def maintenance_line(self, row):
        due = row["Date of Maintenance"]
        status = row["status"]
        if status == "Scheduled" and valid_date(due) and due < date.today().isoformat():
            status += " (overdue)"
        result = f"{row['ID']} | {due} | {status} | {row['Scheduled Maintenance']}"
        if row["status"] == "Completed":
            result += f"\n  Completed: {row.get('completed_at') or 'Unknown'} | By: {row.get('completed_by', 'Unknown')}"
            if row.get("completion_notes"):
                result += f" | Notes: {row['completion_notes']}"
        return result

    def list_maintenance(self):
        rows = sorted(self.data["scheduled_maintenance"], key=lambda r: (r["status"] == "Completed", r["Date of Maintenance"]))
        display_rows(rows, self.maintenance_line)

    def add_maintenance(self):
        description = required("Maintenance description")
        due = ask_date("Scheduled date")
        identity = next_id(self.data, "scheduled_maintenance")
        self.data["scheduled_maintenance"].append({
            "ID": identity, "Scheduled Maintenance": description, "Date of Maintenance": due,
            "status": "Scheduled", "completed_at": None,
        })
        return f"Scheduled maintenance {identity}."

    def complete_maintenance(self):
        row = self.pick("scheduled_maintenance")
        if row["status"] == "Completed":
            raise UserError("This task has already been completed.")
        if confirm(f"Mark {row['ID']} as completed?"):
            notes = input("Completion notes (optional): ").strip()
            row.update(status="Completed", completed_at=timestamp(), completed_by=self.actor, completion_notes=notes)
            return f"Completed {row['ID']}. History retained."
        return "Cancelled."

    def edit_maintenance(self):
        row = self.pick("scheduled_maintenance")
        if row["status"] == "Completed":
            raise UserError("Completed maintenance history cannot be edited.")
        row["Scheduled Maintenance"] = required("Description", row["Scheduled Maintenance"])
        row["Date of Maintenance"] = ask_date("Scheduled date", row["Date of Maintenance"])
        return f"Updated {row['ID']}."

    def maybe_export(self, filename, fields, rows):
        if rows and confirm("Export to CSV?"):
            path = input(f"Filename [{filename}]: ").strip() or filename
            print("Exported to", export_csv(path, fields, rows))

    def resolution_report(self):
        rows = [
            {"Ticket ID": log["TicketID"], "Technician ID": log["TechID"],
             "Technician": name_of(self.data, "technicians", log["TechID"]),
             "Resolution": log["resolutionDescription"], "Date": log["date"]}
            for log in self.data["work_logs"] if "resolutionDescription" in log
        ]
        display_rows(rows, lambda r: f"{r['Ticket ID']} | {r['Technician']} | {r['Date']} | {r['Resolution']}")
        self.maybe_export("resolution_report.csv", ["Ticket ID", "Technician ID", "Technician", "Resolution", "Date"], rows)

    def ticket_report(self):
        rows = []
        response_times, resolution_times = [], []
        for t in self.data["tickets"]:
            response = hours_between(t["created_at"], t["first_response_at"])
            resolution = hours_between(t["created_at"], t["resolved_at"])
            if response is not None:
                response_times.append(response)
            if resolution is not None:
                resolution_times.append(resolution)
            rows.append({
                "Ticket ID": t["TicketID"], "Customer ID": t["CustID"], "Customer": name_of(self.data, "customers", t["CustID"]),
                "Technician ID": t.get("TechID", ""), "Technician": name_of(self.data, "technicians", t.get("TechID")),
                "Issue": t["issueDescription"], "Category": t["category"], "Priority": t["priority"], "Status": t["status"],
                "Created UTC": t["created_at"], "First response UTC": t["first_response_at"],
                "Resolved UTC": t["resolved_at"], "Closed UTC": t["closed_at"],
                "Legacy reported date": t.get("legacy_reported_date", ""),
                "Response hours": f"{response:.2f}" if response is not None else "",
                "Resolution hours": f"{resolution:.2f}" if resolution is not None else "",
                "Response SLA": sla_state(t, "response"), "Resolution SLA": sla_state(t, "resolution"),
            })
        print("Response = first logged work/resolution, not first customer contact.")
        print("Resolution = latest resolution measured from original creation, including reopened time.")
        for label, durations in (("Average recorded response", response_times), ("Average resolution", resolution_times)):
            print(f"{label}: " + (f"{statistics.mean(durations):.2f} h ({len(durations)} known)" if durations else "Unknown"))
        print("Unknown historical timestamps are excluded from averages.")
        display_rows(rows, lambda r: f"{r['Ticket ID']} | {r['Status']} | Response SLA: {r['Response SLA']} | Resolution SLA: {r['Resolution SLA']}")
        if rows:
            self.maybe_export("ticket_report.csv", list(rows[0]), rows)

    def technician_report(self):
        rows = []
        for tech in self.data["technicians"]:
            identity = tech["TechID"]
            logs = [l for l in self.data["work_logs"] if l["TechID"].casefold() == identity.casefold()]
            assigned = [t for t in self.data["tickets"] if str(t.get("TechID", "")).casefold() == identity.casefold() and t["status"] in ACTIVE]
            row = {
                "Technician ID": identity, "Technician": f"{tech['firstName']} {tech['lastName']}",
                "Active assigned tickets": len(assigned),
                "Work log entries": sum("workDescription" in l for l in logs),
                "Resolution entries": sum("resolutionDescription" in l for l in logs),
            }
            rows.append(row)
        print("Counts are entries, not unique resolved tickets or a productivity ranking.")
        display_rows(rows, lambda r: f"{r['Technician ID']} | {r['Technician']} | Active: {r['Active assigned tickets']} | Work: {r['Work log entries']} | Resolutions: {r['Resolution entries']}")
        if rows:
            self.maybe_export("technician_report.csv", list(rows[0]), rows)

    def sla_report(self):
        rows = []
        for ticket in self.data["tickets"]:
            created = parsed_time(ticket["created_at"])
            targets = ticket["sla"]
            row = {
                "Ticket ID": ticket["TicketID"], "Priority": ticket["priority"], "Status": ticket["status"],
                "Response due UTC": (created + timedelta(hours=targets["response_hours"])).isoformat() if created and targets else "",
                "Resolution due UTC": (created + timedelta(hours=targets["resolution_hours"])).isoformat() if created and targets else "",
                "Response SLA": sla_state(ticket, "response"), "Resolution SLA": sla_state(ticket, "resolution"),
            }
            rows.append(row)
        for phase in ("Response SLA", "Resolution SLA"):
            counts = Counter(r[phase] for r in rows)
            print(phase + ": " + ", ".join(f"{state} {counts[state]}" for state in ("Met", "Pending", "Overdue", "Breached", "Unknown")))
        display_rows(rows, lambda r: f"{r['Ticket ID']} | {r['Priority']} | Response {r['Response SLA']} | Resolution {r['Resolution SLA']}")
        if rows:
            self.maybe_export("sla_report.csv", list(rows[0]), rows)

    def configure_smtp(self):
        if self.role != "admin":
            raise UserError("Administrator access required.")
        current = local_smtp_settings()
        print("These local settings are shared by the CLI and GUI. Environment variables override them.")
        print("Passwords are never saved here. See README for keyring or environment setup.")
        enabled = select_option("Email notifications", ("Enabled", "Disabled"),
                                "Enabled" if current["enabled"] else "Disabled")
        host = required("SMTP hostname", current["host"])
        mode = select_option("Connection security", ("starttls", "ssl"), current["mode"])
        old_port = str(current["port"])
        port = required("SMTP port (enter auto for mode default)", old_port or "auto")
        sender = required("Sender email", current["sender"])
        source = select_option("Password source", ("keyring", "environment", "none"), current["password_source"])
        username = "" if source == "none" else required("SMTP username", current["username"])
        values = {"enabled": enabled == "Enabled", "host": host, "port": "" if port.lower() == "auto" else port,
                  "mode": mode, "sender": sender, "username": username, "password_source": source}
        validate_smtp_settings(values)
        if confirm("Save local SMTP settings?"):
            return save_smtp_settings(values)
        return "SMTP settings unchanged."

    def configure_sla(self):
        print("Targets use elapsed hours, including nights, weekends and holidays.")
        print("Changes apply to new tickets and tickets whose priority changes.")
        priority = select_option("Priority to configure", PRIORITIES)
        old = self.data["settings"]["sla"][priority]
        new = {}
        for phase in ("response", "resolution"):
            key = f"{phase}_hours"
            while True:
                value = required(f"{phase.capitalize()} target (hours, 1–8760)", str(old[key]))
                if value.isdigit() and 1 <= int(value) <= 8760:
                    new[key] = int(value)
                    break
                print("Enter a whole number from 1 to 8760.")
        if new["response_hours"] > new["resolution_hours"]:
            raise UserError("Response target must not exceed resolution target.")
        self.data["settings"]["sla"][priority] = new
        return f"Updated {priority} SLA targets: {new['response_hours']} h response / {new['resolution_hours']} h resolution."

    def notify(self, ticket):
        settings = smtp_settings()
        if not settings:
            raise UserError("SMTP is disabled. Enable and configure it through Administration.")
        customer = find(self.data, "customers", ticket["CustID"])
        if not customer or not email_valid(customer["email"]):
            raise UserError("Customer is missing or the email address is invalid.")
        recipient = customer["email"]
        subject = f"Helpdesk ticket {ticket['TicketID']} – {ticket['status']}"
        body = (f"Hello {customer['firstName']},\n\nThis is an update on your support ticket.\n"
                f"Ticket: {ticket['TicketID']}\nStatus: {ticket['status']}\n"
                f"Priority: {ticket['priority']}\n\nKind regards,\nIT Helpdesk\n")
        print(f"To: {recipient}\nSubject: {subject}\n\n{body}")
        if not confirm("Send this email?"):
            return "Email cancelled."
        config = smtp_config(settings)
        send_email(config, recipient, subject, body)
        print("SMTP server accepted the email; recording activity. Acceptance does not guarantee delivery.")
        ticket_event(ticket, self.actor, "Customer status email accepted by SMTP server")
        return f"Status email accepted by SMTP server for {ticket['TicketID']}."

    def email_ticket(self):
        return self.notify(self.pick("tickets"))

    def backup(self):
        if not self.path.exists():
            raise UserError("Save at least one record first.")
        destination = make_backup(self.path)
        return f"Backup saved: {destination}"

    def restore(self):
        folder = backup_dir(self.path)
        rows = sorted(folder.glob("*.json"), reverse=True) if folder.exists() else []
        if not rows:
            return "No backups available."
        print("Restore replaces helpdesk records and SLA settings. Current users and audit history are kept.")
        for i, path in enumerate(rows, 1):
            print(f"{i}. {path.name}")
        number = required("Backup number")
        if not number.isdigit() or not 1 <= int(number) <= len(rows):
            raise UserError("Invalid selection.")
        path = rows[int(number) - 1]
        if not path.is_file():
            raise UserError("Backup no longer exists.")
        backup = load_data(path)
        if not confirm(f"Restore {path.name}? Current data will first be backed up"):
            return "Cancelled."
        backup["users"] = self.data["users"]
        backup["audit_log"] = self.data["audit_log"]
        # Do not reuse issued identifiers after restoring an older snapshot.
        for collection, number in self.data["counters"].items():
            backup["counters"][collection] = max(backup["counters"].get(collection, 0), number)
        self.data = backup
        return f"Restored {path.name}."

    def list_users(self):
        display_rows(self.data["users"], lambda u: f"{u['username']} | {u['role']} | {'Enabled' if u['enabled'] else 'Disabled'}")

    def add_user(self):
        first = not self.authenticated
        if first:
            print("This enables login protection for future sessions. Keep the administrator password safe.")
        username = validated("Username", lambda x: bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", x)),
                             "Use 1–40 letters, digits, dots, hyphens or underscores.")
        if self.find_user(username):
            raise UserError("Username already exists.")
        role = "admin" if first else select_option("Role", ROLES, "operator")
        user = {"username": username, "role": role, "enabled": True}
        set_password(user, ask_password())
        self.data["users"].append(user)
        if first:
            self.actor, self.role = username, "admin"
        return f"Created {'initial administrator' if first else role + ' account'}: {username}."

    def change_password(self):
        user = self.find_user(self.actor)
        if user is None:
            raise UserError("Create an administrator account before changing passwords.")
        if not verify_password(user, getpass.getpass("Current password: ")):
            raise UserError("Current password is incorrect.")
        set_password(user, ask_password())
        return f"Password updated for {self.actor}."

    def manage_user(self):
        user = self.find_user(required("Username"))
        if not user:
            raise UserError("Account not found.")
        if user["username"].casefold() == self.actor.casefold():
            raise UserError("Use Change own password. You cannot disable or change your own role.")
        action = select_option("Action", ("Change role", "Enable", "Disable", "Reset password"))
        if action == "Change role":
            user["role"] = select_option("New role", ROLES, user["role"])
        elif action == "Enable":
            user["enabled"] = True
        elif action == "Disable":
            if not confirm(f"Disable {user['username']}?"):
                return "Cancelled."
            user["enabled"] = False
        else:
            if not confirm(f"Reset password for {user['username']}?"):
                return "Cancelled."
            set_password(user, ask_password())
        return f"{action}: {user['username']}."

    def view_audit(self):
        display_rows(list(reversed(self.data["audit_log"])),
                     lambda r: f"{r.get('at', '?')} | {r.get('by', '?')} | {r.get('action', '?')} | {r.get('detail', '?')}")

    def main(self):
        print(f"IT Helpdesk and Ticket Management System v{VERSION}")
        print(f"Data: {self.path}")
        if not self.login():
            print("Login failed. Exiting.")
            return
        tickets = self.submenu("Ticket Management", [
            ("List all tickets", lambda: display_rows(self.data["tickets"], self.ticket_line), "read"),
            ("Search and filter tickets", self.search_tickets, "read"),
            ("View ticket details and history", self.ticket_detail, "read"),
            ("Create ticket", self.add_ticket, "write"),
            ("Assign / reassign technician", self.assign_ticket, "write"),
            ("Edit active ticket", self.edit_ticket, "write"),
            ("Start ticket (In Progress)", self.start_ticket, "write"),
            ("Resolve ticket", lambda: self.add_log(resolution=True), "write"),
            ("Close resolved ticket", self.close_ticket, "write"),
            ("Reopen ticket", self.reopen_ticket, "write"),
            ("Send customer status email", self.email_ticket, "write"),
            ("Link a legacy helpdesk record", self.migrate_helpdesk, "write"),
        ])
        logs = self.submenu("Work Logs and Resolutions", [
            ("View work logs and resolutions", self.show_logs, "read"),
            ("View logs for a ticket", lambda: self.show_logs(self.pick("tickets")["TicketID"]), "read"),
            ("View ticket resolution history", lambda: self.show_logs(self.pick("tickets")["TicketID"], resolutions=True), "read"),
            ("Add work log", self.add_log, "write"),
        ])
        maintenance = self.submenu("Scheduled Maintenance", [
            ("List schedules and completed history", self.list_maintenance, "read"),
            ("Add scheduled maintenance", self.add_maintenance, "write"),
            ("Edit scheduled maintenance", self.edit_maintenance, "write"),
            ("Mark maintenance completed", self.complete_maintenance, "write"),
        ])
        reports = self.submenu("Reports", [
            ("Resolution report / CSV", self.resolution_report, "read"),
            ("Ticket workload and response report / CSV", self.ticket_report, "read"),
            ("Technician activity report / CSV", self.technician_report, "read"),
            ("SLA report / CSV", self.sla_report, "read"),
        ])
        administration = self.submenu("Administration", [
            ("Change own password", self.change_password, "self"),
            ("Configure SLA targets", self.configure_sla, "admin"),
            ("Configure SMTP email", self.configure_smtp, "admin"),
            ("Create administrator / user", self.add_user, "admin"),
            ("List users", self.list_users, "admin"),
            ("Manage user accounts", self.manage_user, "admin"),
            ("View audit history", self.view_audit, "admin"),
            ("Create manual backup", self.backup, "admin"),
            ("Restore previous backup", self.restore, "admin"),
        ])
        self.menu(f"Main Menu | {self.actor} ({self.role})", [
            ("Dashboard", self.dashboard, "read"),
            ("Customer Management", self.people_menu("customers", "Customer Management"), "read"),
            ("Technician Management", self.people_menu("technicians", "Technician Management"), "read"),
            ("Ticket Management", tickets, "read"),
            ("Work Logs and Resolutions", logs, "read"),
            ("Hardware Inventory", self.asset_menu("hardware_inventory", "Hardware Inventory"), "read"),
            ("Software Inventory", self.asset_menu("software_inventory", "Software Inventory"), "read"),
            ("Scheduled Maintenance", maintenance, "read"),
            ("Reports", reports, "read"),
            ("Administration", administration, "read"),
        ], root=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="IT Helpdesk and Ticket Management System")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--data-file", type=Path, default=DATA_FILE,
                        help="Alternate JSON file (useful for testing; default is TicketManagement.json beside this script)")
    args = parser.parse_args(argv)
    path = args.data_file.expanduser().resolve()
    try:
        with session_lock(path):
            Helpdesk(path).main()
    except (DataError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nExiting.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
