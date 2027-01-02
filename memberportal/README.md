# Getting started (Django backend)

First step is to grab a copy of this repository. You will need to make sure you have python installed,
3.7 or newer, as that's the only version it has been tested on. Make sure you also install pip so that you can install
all the dependencies.

To install python 3/pip and the requirements, run the commands below _from within this folder_.

## Linux (Ubuntu)

Make sure you have all the common programming dependencies installed:

```bash
sudo apt install build-essential libssl-dev libffi-dev python3-dev python3 python3-pip python3-venv
```

Then create a virtual environment and install our python dependencies:

```bash
python3 -m venv venv
source venv/bin/activate
pip3 install -r requirements.txt
```

You should see `(venv) $` at your command prompt, letting you know that you’re running the proper virtualenv install. To deactivate, you can just run the following to deactivate the environment.

```bash
deactivate
```

## macOS

You should install and use python3 with virtualenv on macOS. You may also need to install `mysql` via brew if you don't have it already.

```bash
brew install python3 mysql
pip3 install virtualenv
virtualenv venv
source venv/bin/activate
pip3 install -r requirements.txt
```

You should see `(venv) $` at your command prompt, letting you know that you’re running the proper virtualenv install. To deactivate, you can just run the following to deactivate the environment.

```bash
deactivate
```

#### Notes

If you're running macOS Big Sur (and/or an Apple Silicon Mac), you may need to run this command to install the dependencies:

```
CFLAGS='-I/usr/local/opt/zlib/include -L/usr/local/opt/zlib/lib' pip3 install -r requirements.txt
```

## Windows

Please follow the instructions below to setup dev environment in Windows (tested in Windows 7 & 10).

- Download & install Python 3.7+ from [here](https://www.python.org/downloads/)
- CD into the cloned repository.
- Assuming `pip` and `virtualenv` is already installed as part of the package, execute: `py -3 -m venv venv`
- Activate the venv by running: `venv\Scripts\activate`
- Install dependencies by running: `pip install -r requirements-win.txt`
- You're all set up. Follow the instructions below to start the dev server.

## Running the dev server

In production, we have an nginx reverse proxy setup. For development however, it's useful to use the built in
development server. First we need to make sure we have a local sqlite database with the correct migrations applied, and default database.

You probably won't be able to create a log file and database in the default location. You should set a couple of
environment variables like below to create them locally when developing:

To run the Django database migrations:

```bash
MM_LOG_LOCATION=errors.log MM_DB_LOCATION=db.sqlite3 python3 manage.py migrate
```

After running that you should see something like this:

```bash
Operations to perform:
  Apply all migrations: access, admin, auth, causes, contenttypes, profile, sessions, memberbucks
Running migrations:
  Applying causes.0001_initial... OK
  Applying auth.0001_initial... OK
  ...
```

Now load some initial data into the database:

```bash
MM_LOG_LOCATION=errors.log MM_DB_LOCATION=db.sqlite3 python3 manage.py loaddata fixtures/initial.json
```

If that completes with no errors (warnings are ok) run the command below to start the development server.

```bash
MM_LOG_LOCATION=errors.log MM_DB_LOCATION=db.sqlite3 python3 manage.py runserver
```

You should see something like this:

```bash
Django version 2.0.7, using settings 'membermatters.settings'
Starting development server at http://127.0.0.1:8000/
```

Now that the backend API is running, you can head over to the [frontend](/frontend) folder and follow those instructions to get the frontend UI running.

## Stripe Webhooks
If you want to test Stripe webhooks you can use the stripe CLI to forward webhooks to your local dev server.
To do so, you will need to install the stripe CLI and login to your stripe account.
Click [here](https://dashboard.stripe.com/test/webhooks/create?endpoint_location=local) for detailed instructions from 
Stripe.

Once you're set up, run the following command to forward webhooks to your local dev server:

```bash
stripe listen --skip-verify --events invoice.paid,invoice.payment_failed,customer.subscription.deleted --forward-to localhost:8080/api/billing/stripe-webhook/
```

Finally, check that you're running the frontend proxy on port 8080 and configure the signing secret in the Constance 
settings.
You can find the local signing secret in the command line output after running `stripe listen` above.
It will start like this `whsec_...`

You can also trigger common events like `invoice.paid` using the CLI like this:
```bash
stripe trigger invoice.paid
```

## Legacy sync

`python3 manage.py legacy_sync` is a dry-run unless `--apply` is given. By
default it only adds members who are not yet in MemberMatters, and never changes
an existing member's details, state, fob, or household. An unlinked account with
a matching email only has its legacy MemberID recorded.

- A new member with no email in the legacy system is skipped and reported as
  `new_member_missing_email`. They are added by a later run once they have one.
- A new member joins their existing legacy household group without changing its
  primary. A group is created when no one in the household is already in
  MemberMatters.
  `household_needs_review` means a group would have to include existing members,
  so set it up by hand. It is reported only on the run that creates the member,
  so keep the reports.
- An existing account under a different email is not recognized. Check the
  `member_created` entries in the dry-run for duplicates before applying.
- A new active member gets the doors and interlocks that all members have by
  default. Existing members' access is not changed.
- Later changes in the legacy system, including lapses and lost fobs, must be
  entered in MemberMatters by hand.

`--overwrite` restores full reconciliation, which replaces MemberMatters values
with legacy values. `--only` and `--member` require it. The fob reconciliation
rules below describe this mode for existing members.

### Nightly sync on staging

This temporary job runs only on the staging Docker host. The crontab runs a
host copy of [legacy_sync_nightly.sh](../docker/legacy_sync_nightly.sh) daily
at 08:00 in cron's time zone.

```cron
0 8 * * * /home/kevin/membermatters-staging-backups/legacy_sync_nightly.sh >> /home/kevin/membermatters-staging-backups/nightly.log 2>&1
```

Updating the web image does not update the host copy. To install or refresh it,
run these commands from the repository root as the staging cron user. Set the
log permissions before the first run because cron opens the log before the
script starts.

```sh
umask 077
backups="$HOME/membermatters-staging-backups"
mkdir -p "$backups"
touch "$backups/nightly.log"
chmod 600 "$backups/nightly.log"
install -m 700 docker/legacy_sync_nightly.sh "$backups/legacy_sync_nightly.sh"
```

With no arguments, the script targets `membermatters-staging`. It backs up
PostgreSQL before applying the add-only sync. The web container runs migrations
at startup. The nightly job leaves existing members' fobs and states unchanged.

```sh
docker exec membermatters-staging-mm-webapp-1 python manage.py legacy_sync --apply
```

Check `nightly.log` for `FAILED` or `MANUAL REVIEW REQUIRED`. The summary
contains counts and a path to the detailed report. Approved email owners and
their synthetic fallbacks stay in the report and do not trigger review. If only
the summary failed, check the report before retrying. The import already ran.

Each timestamped directory under `~/membermatters-staging-backups/nightly/`
contains sensitive member data. The script creates owner-only directories and
files for the PostgreSQL dump, `report.json` and `error.log`. Successful runs
clean up run directories older than 30 days. This cleanup excludes `nightly.log`.
The dumps reside on the same VM as the database and cannot protect against
loss of that VM.

At production cutover, remove the staging cron entry. Review the remaining
reports and retire the backups after the retention period. Automatic cleanup
stops when the cron job stops.

## Legacy email collision approvals

The legacy sync reports shared selected email addresses for review. A decision
identifies the legacy member who keeps the real address and records all members
in that collision. The other members receive synthetic addresses, subject to
the existing rule that an existing real address is never replaced with a
synthetic one.

After setting the legacy database connection environment variables, preview a
decision with the actual shared address and approved owner:

```bash
python3 manage.py legacy_email_approve \
  --email shared@example.com --owner-member-id 123
```

Review the listed legacy MemberIDs. Add `--apply` only after review to save the
decision in the MemberMatters database. The legacy database is only read.
Repeat for each collision, then run `python3 manage.py legacy_sync --dry-run`
and review its report. When a collision is unresolved or an approval is stale,
the dry-run reports email issues without planning other changes, and `--apply`
stops before writing anything, including when `--member` or `--only` is used.
If the set of members sharing an address changes, review
and approve the updated collision again. If the address is no longer shared,
preview removal of the obsolete approval with:

```bash
python3 manage.py legacy_email_approve --email shared@example.com --remove
```

Add `--apply` to remove it. Reports may contain personal data; store them
securely, preferably outside the repository. Git and Docker ignore rules cover
the default report paths, but not every possible custom filename or location.

## Legacy fob reconciliation

The reconciliation reads `access_fobs` from the legacy membership
database, not the separate legacy door-access database. One nonblank fob that
fits the RFID field and is not assigned to another member can replace an
existing fob only with `--overwrite`. Missing or blank fobs do not clear existing
values. Multiple source fobs, overlong values, and ownership conflicts are reported for review
and leave the existing value unchanged. These checks do not prove that a
physical fob works. The separate door-access CSV importer is not part of this
reconciliation.

The separate legacy door-access CSV importer writes `fobs_multiple.csv` for
members matched to multiple distinct fobs. It includes each candidate's
validity dates and skips those members even with `--apply`; dates do not prove
which fob is current. Review all reports securely before applying changes.

## Linter

As explained below, this projects uses a linter (called "Black") to fix common errors, and to enforce consistent code style/standards.

You can manually run the black linter with the following command in this folder: `black . `

Note that the command above will automatically try to correct any issues that are detected. If you just want to check
your code without automatically applying fixes, you can use: `black --check .`

Failure to ensure your code is compliant with our code formatting and linting standards may result
in rejection of your pull request so please make sure you complete this step.

# Contributing Guidelines

Please use best practices while contributing. This includes writing clean code (messy/hacky
code will be rejected) and making sure it's well commented. Try to think of the next person who comes along so use
variable names that make sense and avoid weird tricks that not everyone will understand.

Please work on existing issues (use comments to clarify/discuss things). If you want to fix undocumented
bugs or add new things, then open an issue for discussion.

Once you are happy with your changes, please open a pull request to merge them into dev. Your changes will be reviewed
and accepted/rejected.

Note to collaborators with push permission: Do not push directly to master. You should push all changes to a feature
branch first (`feature/<feature_name>`). When you are happy with it submit a pull request for merging into main. We use
tags to manage versions, so `main` contains the latest "development" version, and this is tagged when a new
version is released.

We use eslint, prettier and black for code linting and formatting. These are set up as pre-commit
hooks. These are a requirement and anything that fails these rules may not be accepted. If you
would like to suggest changes to the eslint config please open an issue. If you have a specific use
case, you may disable eslint rules on a line by line basis. Any global disables will be rejected
unless you have a good reason.

# Notes

You will need to re-run the database migration every time the db models change. You may see random database related errors such as column does not exist if you forget to do this. You can do that by running:

`MM_LOG_LOCATION=errors.log MM_DB_LOCATION=db.sqlite3 python3 manage.py migrate`
