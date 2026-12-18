# MaandelijksFactuur

A Windows desktop app for managing recurring monthly invoices. It creates an
invoice PDF for each active template, reminds you when an invoice is due, and
lets you prepare an email for manual sending. It never sends email by itself.

## Requirements

- Windows 10 or later
- Python 3.10+
- A MySQL server reachable from this PC

Install MySQL separately, then run `app\setup_mysql.sql` as a MySQL
administrator (for example, in MySQL Workbench). Before running it, replace
`replace-this-password` in the script with a strong password. It creates the
database and app user, and grants the permissions needed by the app.

Edit `app\config.json` to configure the database connection (host, port,
database name, and username), seller details printed on invoices, reminder
intervals, and the optional PDF data directory. Leave `data_directory` empty to
use `%LOCALAPPDATA%\MaandelijksFactuur`.

The database password must remain outside the config file. Set this Windows
**user** environment variable before launching the app:

- `MAANDELIJKSFACTUUR_DB_PASSWORD`

Existing environment variables for database and seller fields still override
their corresponding values in `app\config.json`.

The database user needs permission to create the app's tables on first launch.
Invoice PDFs are saved under `%LOCALAPPDATA%\MaandelijksFactuur\invoices`.
Data from the earlier SQLite prototype is not automatically migrated: it did
not store recurring schedules or invoice line details. Its
`invoices.sqlite3` file is left untouched.

## Run

Install dependencies and open the editor:

```powershell
py -m pip install -r app\requirements.txt
pyw app\main.py
```

On a normal launch, the app registers a per-user Windows startup entry. At
startup it runs hidden with a system-tray icon; **Open invoices** opens the
editor. Closing the editor does not stop the checker. Use the tray menu's
**Exit** command to stop it. The **Start with Windows** tray option controls
automatic startup. If MySQL is not reachable, the checker retries every minute.

Create a monthly template with its billing day, customer, one recurring service
line, price, and VAT rate. Days past the end of a month are clamped to that
month's last day. Invoices receive one global sequential number. The template's
first invoice and all missed months up to today are generated when the app next
checks. Editing a template changes future invoices; existing unsent invoices
can be edited individually, while sent invoices are locked.

Configure each template's email subject and body (using `{customer}`,
`{invoice_number}`, and `{period}` placeholders) and whether its generated
invoice PDF should be attached. Select an invoice to open its PDF, mark it as
sent, or open a prefilled draft in Classic Outlook. The draft includes the PDF
when enabled; review it and send it yourself. Automatic attachment requires
Classic Outlook; New Outlook does not support this integration. Due invoices
are notified once per day; overdue unsent invoices are reminded again each day.
Email settings are saved with each invoice, so template edits affect future
invoices only. Existing databases are updated automatically when the app starts.

## Tests

The tests use an isolated SQLite database and don't require a running MySQL
server:

```powershell
py -m unittest discover -s app
```
