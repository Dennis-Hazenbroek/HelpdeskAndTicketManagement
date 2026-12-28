# IT Helpdesk and Ticket Management System

A Python-based helpdesk application for managing IT support requests, customers, technicians, inventory and scheduled maintenance. It is designed for small IT support teams and local, single-instance use, without requiring a database server.

The project offers two interfaces that use the same JSON data format: a menu-driven command-line interface (CLI) and a desktop graphical user interface (GUI) built with Tkinter.

**Project status:** CLI v1.0.0 · GUI v1.0.0-gui (desktop testing in progress)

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
| Email notifications | Preview and confirm customer status updates before sending via SMTP |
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
- **Bash** and the Linux Secret Service keyring for the optional CLI launcher

The applications use the Python standard library; no third-party Python packages or database server are required. Tkinter may need to be installed separately on some Linux distributions.

## Repository structure

Use the following filenames when placing the project files in the repository. If downloaded attachments have a numeric suffix such as `(2)`, rename them to match the names below.

```text
ITHelpdeskandTicketManagementSystem/
├── ITHelpdeskandTicketManagementSystem_v1_0.py
├── ITHelpdeskandTicketManagementSystem_GUI_v1_0.py
├── run_helpdesk.sh
└── README.md
```

The JSON data, backups, lock file and exported reports are created locally as needed and should not be committed to a public repository.

## Getting started

### Requirements

- Python 3 and a terminal.
- A graphical desktop environment with Tkinter for the GUI.
- An SMTP account and a configured password if email notifications are required.
- On Linux, Bash and `secret-tool` if using the optional keyring-based launcher.

On Linux Mint or another Debian/Ubuntu-based distribution, install Tkinter and the optional keyring command-line utility if needed:

```bash
sudo apt install python3-tk libsecret-tools
```

Download or clone the repository, then open a terminal in the project directory.

### Run the GUI

```bash
python3 ITHelpdeskandTicketManagementSystem_GUI_v1_0.py
```

Alternatively, on Linux:

```bash
chmod +x ITHelpdeskandTicketManagementSystem_GUI_v1_0.py
./ITHelpdeskandTicketManagementSystem_GUI_v1_0.py
```

The GUI offers sidebar navigation, searchable tables, ticket detail views and forms for entering and updating records. Email sending is performed in a background worker so the interface can continue displaying progress.

### Run the CLI

```bash
python3 ITHelpdeskandTicketManagementSystem_v1_0.py
```

Alternatively, on Linux:

```bash
chmod +x ITHelpdeskandTicketManagementSystem_v1_0.py
./ITHelpdeskandTicketManagementSystem_v1_0.py
```

The CLI presents a numbered menu for accessing the same core helpdesk modules.

### Optional CLI launcher

A Bash launcher, `run_helpdesk.sh`, can retrieve the SMTP password from the Linux keyring and start the CLI application automatically.

After configuring it with your own SMTP settings and storing the password securely in your unlocked keyring:

```bash
chmod +x run_helpdesk.sh ITHelpdeskandTicketManagementSystem_v1_0.py
./run_helpdesk.sh
```

The launcher expects the CLI script to be in the same directory and to have the filename shown above. If it cannot retrieve the password, it exits rather than starting the CLI. You can instead run the Python script directly when email is not required.

The GUI is standalone and does not need the shell launcher.

## Email configuration

Customer status emails are optional and require explicit confirmation before sending. The ticket changes are saved before email sending, so a delivery failure does not undo the ticket update.

The following environment variables are supported:

| Variable | Description | Example |
| --- | --- | --- |
| `HELPDESK_SMTP_HOST` | SMTP server hostname | `smtp.example.com` |
| `HELPDESK_SMTP_PORT` | SMTP server port | `587` (STARTTLS) or `465` (implicit TLS) |
| `HELPDESK_SMTP_MODE` | Connection encryption mode | `starttls` or `ssl` |
| `HELPDESK_SMTP_USER` | SMTP account username | `helpdesk@example.com` |
| `HELPDESK_SMTP_FROM` | Sender email address | `helpdesk@example.com` |
| `HELPDESK_SMTP_PASSWORD` | SMTP account password or application-specific password | Set securely at runtime |

Example configuration for an authenticated SMTP service in Bash (replace the example settings with those of your provider):

```bash
export HELPDESK_SMTP_HOST="smtp.example.com"
export HELPDESK_SMTP_PORT="587"
export HELPDESK_SMTP_MODE="starttls"
export HELPDESK_SMTP_USER="helpdesk@example.com"
export HELPDESK_SMTP_FROM="helpdesk@example.com"

read -rsp "SMTP password: " HELPDESK_SMTP_PASSWORD
echo
export HELPDESK_SMTP_PASSWORD

python3 ITHelpdeskandTicketManagementSystem_GUI_v1_0.py

unset HELPDESK_SMTP_PASSWORD
```

Run the CLI Python script instead if preferred. Use an application-specific password if required by your mail provider.

### Linux keyring (optional)

To configure the existing keyring lookup, store a password under the service attributes used by the launcher:

```bash
secret-tool store --label="IT Helpdesk SMTP" application it-helpdesk
```

Enter the SMTP password when prompted. The launcher retrieves the password from the keyring at runtime; it does not need to be included in the script. The current GUI also supports the existing keyring lookup for its original configured Gmail account. For other SMTP accounts, supply the environment variables described above.

**Note:** The original local configuration contains account-specific SMTP defaults in the shell launcher and GUI source. Before publishing the project publicly, generalise those defaults or make them configurable without embedding a personal email address. Do not place SMTP passwords, tokens or real customer information in source control.

SMTP server acceptance is recorded in the ticket history; it does not guarantee that the message reaches the recipient.

## Data storage and backups

Both versions use `TicketManagement.json` in the directory containing the Python script. JSON records are validated, and data changes are saved using atomic file replacement. A backup of the previous data is created before an existing JSON file is replaced.

The system maintains customers, technicians, tickets, work logs, hardware and software inventory, scheduled maintenance, settings, user accounts and audit history. Legacy helpdesk records can be linked to new tickets without discarding the original records.

Backups are stored in the `TicketManagement_backups/` directory. Administrators can create a manual backup or restore a previous backup through the application. Restore retains the current user accounts, audit history and highest issued ID counters.

### Use a separate test data file

The GUI and CLI both accept the `--data-file` option. This is useful for testing without changing live records:

```bash
python3 ITHelpdeskandTicketManagementSystem_GUI_v1_0.py --data-file test_data.json
```

Both applications support an operating-system-level session lock. Close one version before opening the other with the same data file. The application is designed for local, single-instance use rather than simultaneous access by a team over a network.

## Security and administration

The application starts in local mode if no application accounts exist. Open **Administration** and create an initial administrator account to enable login protection for subsequent sessions.

| Role | Access |
| --- | --- |
| Administrator | Full application access, including account management, deletion, SLA settings and backup restoration |
| Operator | View, create and update helpdesk records and send customer email notifications |
| Viewer | Read-only access to helpdesk records and reports |

Users with accounts can change their own password. Application passwords are stored as salted PBKDF2-HMAC-SHA256 hashes rather than plaintext. SMTP passwords are separate from application passwords and should be provided through the keyring or environment variables.

Application roles are not a substitute for operating-system file permissions. Keep data files and backups in a private directory accessible only to authorised users.

### Recommended Git ignore rules

Add a `.gitignore` file with rules such as:

```gitignore
# Local helpdesk records, backups and locks
TicketManagement.json
TicketManagement.json.lock
TicketManagement_backups/
test_data.json
test_data.json.lock
test_data_backups/

# Local report exports and configuration
*.csv
.env
.env.*
!.env.example

# Python-generated files
__pycache__/
*.py[cod]
.venv/
```

If you use an alternative data filename, also ignore that file, its lock and its backup directory. Review staged changes before committing to GitHub; ignore rules do not remove files that are already tracked.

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

The CLI has been tested with live SMTP email delivery. The initial GUI version passed automated checks covering:

- Python syntax and compatibility with the CLI JSON format.
- Ticket lifecycle and legacy record linking.
- Inventory, maintenance and CSV reporting.
- User permissions, backups and restoration.
- Transaction rollback, input validation and session locking.
- SMTP environment configuration and simulated Linux keyring retrieval.

The GUI still requires desktop visual and live SMTP delivery testing. It should be treated as a version under evaluation, not a fully validated production release. No graphical screenshot is included until the interface has been tested on a real desktop.

## Author

**Dennis Hazenbroek** — IT professional with a background in technical support, Linux and IT operations.

This project demonstrates practical Python development, user-interface design, JSON persistence, support workflow modelling and secure email integration.

Portfolio: [dennishazenbroek.com](https://www.dennishazenbroek.com/)
