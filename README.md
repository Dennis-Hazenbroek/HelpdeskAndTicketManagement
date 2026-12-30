# IT Helpdesk and Ticket Management System

A Python-based helpdesk application for managing IT support requests, customers, technicians, inventory and scheduled maintenance. It is designed for small IT support teams and local, single-instance use, without requiring a database server.

The project offers two interfaces that use the same JSON data format: a menu-driven command-line interface (CLI) and a desktop graphical user interface (GUI) built with Tkinter.

**Project status:** CLI v1.1.0-rc2 · GUI v1.1.0-rc2-gui (release candidates; final display check pending)

## Features

| Module | Capabilities |
| --- | --- |
| Dashboard | Active tickets, priority counts, SLA attention, maintenance reminders and inventory totals |
| Ticket management | Create, search, filter, edit, assign, start, resolve, close and reopen support tickets |
| Customer management | Maintain customer contact records |
| Technician management | Maintain technician records and ticket assignments |
| Work logs | Record work performed, resolutions and ticket activity history |
| Hardware and software inventory | Add, view, edit and remove inventory records |
| Scheduled maintenance | Schedule work, track overdue tasks and retain completion history |
| Service level agreements (SLAs) | Configure response and resolution targets by priority and monitor compliance |
| Reporting | Ticket workload, response and resolution reports, technician activity and SLA reports, with CSV export |
| Email notifications | Configure SMTP locally; preview and confirm customer status updates before sending |
| Administration | User accounts, role-based permissions, password changes, audit history, backups and restoration |

### Ticket lifecycle

```text
Open → Assigned → In Progress → Resolved → Closed
         └───────────────────────→ Resolved

Resolved or Closed tickets can be reopened.
```

Work logs record the first response when work or a resolution is logged. SLA targets use elapsed hours, including weekends and holidays; the resolution duration is measured from the original creation time.

## Technology

- **Python 3** (Python 3.10 or newer recommended)
- **Tkinter** and **ttk** for the desktop interface
- **JSON** for persistent local storage
- **CSV** for report exports
- **SMTP** with TLS for customer email notifications
- **Bash** for the optional CLI launcher and the Linux Secret Service keyring for optional SMTP authentication

The applications use the Python standard library; no third-party Python packages or database server are required. Tkinter may need to be installed separately on some Linux distributions.

## Repository structure

Use the following filenames when placing the project files in the repository. If downloaded attachments have a numeric suffix such as `(2)`, rename them to match the names below.

```text
ITHelpdeskandTicketManagementSystem/
├── ITHelpdeskandTicketManagementSystem_v1_1.py
├── ITHelpdeskandTicketManagementSystem_GUI_v1_1.py
├── run_helpdesk.sh
├── helpdesk_smtp.example.json
├── test_helpdesk_release.py
├── .gitignore
└── README.md
```

The JSON data, backups, lock file and exported reports are created locally as needed and should not be committed to a public repository.

## Getting started

### Requirements

- Python 3 and a terminal.
- A graphical desktop environment with Tkinter for the GUI.
- An SMTP account and a configured password if email notifications are required.
- On Linux, Bash for the optional launcher and `secret-tool` if using keyring authentication.

On Linux Mint or another Debian/Ubuntu-based distribution, install Tkinter and the optional keyring command-line utility if needed:

```bash
sudo apt install python3-tk libsecret-tools
```

Download or clone the repository, then open a terminal in the project directory.

### Run the GUI

```bash
python3 ITHelpdeskandTicketManagementSystem_GUI_v1_1.py
```

Alternatively, on Linux:

```bash
chmod +x ITHelpdeskandTicketManagementSystem_GUI_v1_1.py
./ITHelpdeskandTicketManagementSystem_GUI_v1_1.py
```

The GUI offers sidebar navigation, searchable tables, ticket detail views and forms for entering and updating records. Email sending is performed in a background worker so the interface can continue displaying progress.

### Run the CLI

```bash
python3 ITHelpdeskandTicketManagementSystem_v1_1.py
```

Alternatively, on Linux:

```bash
chmod +x ITHelpdeskandTicketManagementSystem_v1_1.py
./ITHelpdeskandTicketManagementSystem_v1_1.py
```

The CLI presents a numbered menu for accessing the same core helpdesk modules.

### Optional CLI launcher

The optional Bash launcher starts the CLI without embedding an SMTP account or password.

```bash
chmod +x run_helpdesk.sh
./run_helpdesk.sh
```

The GUI is standalone and does not need a shell launcher. Both applications now manage their own SMTP configuration.

## Email configuration

**Email notifications are disabled by default.** Neither program nor the launcher contains a real account address or SMTP password.

### Configure SMTP in either interface

1. Open the Administration section as an administrator.
2. In the CLI choose **Configure SMTP email**; in the GUI select **SMTP settings**.
3. Enable email notifications and enter your server hostname, encryption mode, port, sender address, username and password source.
4. Save the settings. Both interfaces use the same local **`helpdesk_smtp.json`** file beside the Python scripts. Changes apply to the next email without restarting the application.
5. Set up the password using one of the options below, then send a test ticket status update to an address you control.

For Gmail, for example, enter host `smtp.gmail.com`, port `587`, mode `starttls` and your own Gmail address as the SMTP username and sender. Use your mail provider's required authentication credentials. These are examples only; no personal account is preconfigured.

Alternatively, copy the example configuration and edit it locally:

```bash
cp helpdesk_smtp.example.json helpdesk_smtp.json
```

Set `enabled` to `true` only after replacing the example host, sender and username. The password source must be one of:

- `keyring`: retrieve the password from the Linux Secret Service keyring.
- `environment`: use the `HELPDESK_SMTP_PASSWORD` environment variable.
- `none`: no SMTP authentication (for an appropriately configured trusted relay; leave the username blank).

Only STARTTLS and implicit TLS are supported. A blank port automatically selects 587 for STARTTLS or 465 for implicit TLS.

### Linux keyring (recommended for Linux Mint)

For improved security, the keyring entry is scoped to your SMTP hostname and username. Store your credentials once using the exact host (lowercase) and username you configured above:

```bash
SMTP_HOST="smtp.gmail.com"
read -rp "SMTP username: " SMTP_USER
secret-tool store --label="IT Helpdesk SMTP" application it-helpdesk \
  smtp-host "$SMTP_HOST" smtp-user "$SMTP_USER"
unset SMTP_HOST SMTP_USER
```

Enter the SMTP password when prompted by `secret-tool`. Do not enter the password directly in a shell command or commit it to Git.

**Upgrading from v1.0:** The old keyring entry used only `application it-helpdesk`. For security, v1.1 does not silently reuse that unscoped entry. Store the password once with the new hostname and username attributes as shown above. This prevents a changed SMTP host or account from accidentally retrieving the old account's secret. The existing unscoped entry will not be deleted automatically.

### Environment variables (alternative or automated setup)

Values set in the process environment override the equivalent local settings. The following variables are supported:

| Variable | Description | Example |
| --- | --- | --- |
| `HELPDESK_SMTP_ENABLED` | Enable or disable email | `true` |
| `HELPDESK_SMTP_HOST` | SMTP server hostname | `smtp.example.com` |
| `HELPDESK_SMTP_PORT` | SMTP server port | `587` |
| `HELPDESK_SMTP_MODE` | Encryption mode | `starttls` or `ssl` |
| `HELPDESK_SMTP_USER` | SMTP username | `helpdesk@example.com` |
| `HELPDESK_SMTP_FROM` | Sender email | `helpdesk@example.com` |
| `HELPDESK_SMTP_PASSWORD_SOURCE` | Authentication source | `environment`, `keyring`, or `none` |
| `HELPDESK_SMTP_PASSWORD` | Password when source is environment | Set securely at runtime |

For a completely environment-based setup:

```bash
export HELPDESK_SMTP_ENABLED=true
export HELPDESK_SMTP_HOST="smtp.example.com"
export HELPDESK_SMTP_PORT="587"
export HELPDESK_SMTP_MODE="starttls"
export HELPDESK_SMTP_USER="helpdesk@example.com"
export HELPDESK_SMTP_FROM="helpdesk@example.com"
export HELPDESK_SMTP_PASSWORD_SOURCE=environment

read -rsp "SMTP password: " HELPDESK_SMTP_PASSWORD
echo
export HELPDESK_SMTP_PASSWORD

python3 ITHelpdeskandTicketManagementSystem_GUI_v1_1.py

unset HELPDESK_SMTP_PASSWORD
```

Run the CLI script instead if preferred. Existing environment-only setups that supply host and sender still work when no local settings file exists; they infer environment authentication for a supplied username. An existing disabled local configuration must be explicitly enabled.

Passwords never belong in `helpdesk_smtp.json`, the ticket data, source code, backups or report exports. They are obtained only after confirming an email. Both versions save ticket changes before optional email delivery; a missing password, disabled SMTP or delivery failure does not undo ticket changes. Server acceptance is recorded in ticket history but does not guarantee delivery.

## Data storage and backups

Both versions use `TicketManagement.json` in the directory containing the Python script. JSON records are validated, and data changes are saved using atomic file replacement. A backup of the previous data is created before an existing JSON file is replaced.

The system maintains customers, technicians, tickets, work logs, hardware and software inventory, scheduled maintenance, settings, user accounts and audit history. Legacy helpdesk records can be linked to new tickets without discarding the original records.

Backups are stored in the `TicketManagement_backups/` directory. Administrators can create a manual backup or restore a previous backup through the application. Restore retains the current user accounts, audit history and highest issued ID counters.

### Use a separate test data file

The GUI and CLI both accept the `--data-file` option. This is useful for testing without changing live records:

```bash
python3 ITHelpdeskandTicketManagementSystem_GUI_v1_1.py --data-file test_data.json
```

Both applications support an operating-system-level session lock. Close one version before opening the other with the same data file. The application is designed for local, single-instance use rather than simultaneous access by a team over a network. Alternate data files still share the SMTP configuration; disable SMTP or override its settings when testing so you do not email real customers.

## Security and administration

The application starts in local mode if no application accounts exist. Open **Administration** and create an initial administrator account to enable login protection for subsequent sessions.

| Role | Access |
| --- | --- |
| Administrator | Full application access, including account management, deletion, SLA settings and backup restoration |
| Operator | View, create and update helpdesk records and send customer email notifications |
| Viewer | Read-only access to helpdesk records and reports |

Users with accounts can change their own password. Application passwords are stored as salted PBKDF2-HMAC-SHA256 hashes rather than plaintext. SMTP passwords are separate from application passwords and should be provided through the keyring or environment variables.

Application roles are not a substitute for operating-system file permissions. Keep data files and backups in a private directory accessible only to authorised users.

### Safe publishing

A `.gitignore` file is supplied. It excludes local JSON files (including SMTP configuration and ticket data), lock files, backups, CSV exports, environment files, and Python caches. The intentionally generic SMTP example is allowed.

Before the first commit, check the files with `git status` and review staged changes with `git diff --cached`. Do not commit `helpdesk_smtp.json`, actual ticket records, backups, exported reports, passwords or tokens. Only the example configuration belongs in the repository.

Ignore rules do not remove previously tracked files or secrets from Git history. If credentials have already been committed, revoke or rotate them and address the existing history before publishing. Only publish the project source and generic sample configuration; never publish live records or credentials.

## Suggested first run

1. Launch the GUI or CLI.
2. Create an administrator account in the Administration section.
3. Add a customer and technician.
4. Create a new ticket and assign it to a technician.
5. Start work and add a work log.
6. Record the resolution and close the ticket.
7. Generate a ticket report and export it to CSV.
8. Configure SMTP and send a test status email to an address you control.
9. Create a test backup and verify restoration using a separate test data file.

## Testing and current status

RC2 build validation: all 18 automated tests passed, including the three new
headless column-sizing checks. Python compilation and launcher shell syntax
also passed. The live Tk window was not run in the build environment.

The previous CLI release was tested with live SMTP delivery. The v1.1 release candidates preserve the JSON data format and ticket workflow while separating SMTP settings from account credentials.

Run the automated regression suite from the extracted project directory:

```bash
python3 -m unittest -v test_helpdesk_release
```

The suite uses temporary data and configuration files and mocked SMTP and keyring services. It does not send real email or access your actual keyring. It covers shared settings, administrator configuration, environment overrides, missing and malformed configuration, account-scoped keyring retrieval, password handling, TLS transport, ticket persistence, backups, reports and CLI/GUI data compatibility.

All RC1 functional and live SMTP acceptance checks were reported as passing by Dennis on Linux Mint. RC2 adjusts only the graphical layout: the navigation panel now sizes to its actual font and controls, all data tables measure headings and cell contents, columns stretch into available space, narrow windows retain horizontal scrolling, and table row heights follow the font. Long descriptions use the existing detail views for full text. Business logic and SMTP configuration are unchanged. A final local visual check is required, including high-DPI font scaling and scrolling; test using a separate JSON data file before adopting it.

## Author

**Dennis Hazenbroek** — IT professional with a background in technical support, Linux and IT operations.

This project demonstrates practical Python development, user-interface design, JSON persistence, support workflow modelling and secure email integration.

Portfolio: [dennishazenbroek.com](https://www.dennishazenbroek.com/)

## Licence

No licence has been included in the supplied project files. A licence should be selected and added before distributing the repository for others to reuse or modify.
