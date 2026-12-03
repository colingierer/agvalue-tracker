# AgValue Tracker v1.0

Daily tracker of USDA AMS cash grain bids (corn and soybeans) for a U.S. grain
farm. Each run fetches six bids from the USDA AMS MyMarketNews (MARS) API,
labels each one **New / Changed / No change / Failed**, applies the escalation
rule against target sell prices in `reference.csv`, and emails a one-page PDF
summary through AgentMail. Built from the Lab 6 AgAlert Tracker structure.

## Items (all in `config.json`)

| item_id | Report (MARS slug) | Location (`trade_loc`) | Commodity | Value field |
|---|---|---|---|---|
| IL-CORN-NC | Illinois Grain Bids (3192) | North Central | Corn, US #2 Yellow | `avg_price` |
| NE-CORN-E | Nebraska Daily Elevator Grain Bids (3225) | East | Corn, US #2 Yellow | `avg_price` |
| KS-CORN-C | Kansas Daily Grain Bids (2886) | Central | Corn, US #2 Yellow | `avg_price` |
| MN-SOY-S | Southern Minnesota Daily Grain Bids (3049) | South | Soybeans, US #1 | `avg_price` |
| SD-SOY-EC | South Dakota Daily Grain Bids (3186) | East Central | Soybeans, US #1 | `avg_price` |
| MO-SOY-NC | Missouri Daily Grain Bids (2932) | North Central | Soybeans, US #1 | `avg_price` |

Every item is a country-elevator, current-delivery (`current = Yes`) bid in
USD per bushel from `https://marsapi.ams.usda.gov/services/v1.1/reports/{slug}/Report%20Detail`.
The API key is sent as the basic-auth username (per the MARS authentication
docs); `config.json` stores only the variable name `MARS_API_KEY`.

## Layout

```
config.json              items, source, trigger + re-trigger thresholds, email rules, paths
reference.csv            target sell price, criticality, owner, deadline per item
main.py                  orchestration and CLI
agvalue/sources.py       MARS fetch (timeout + 1 retry) and row/field extraction
agvalue/store.py         history.json: value history, run history, last send date
agvalue/rules.py         trigger rule, escalations.json, escalation_log.json, duplicate prevention
agvalue/reference.py     reference.csv loader
agvalue/summary.py       one-page PDF template + page-count check
agvalue/mailer.py        AgentMail send + recipient rules enforced in code
agvalue/runlog.py        run_log.jsonl (one JSON line per run)
fixtures/                simulated readings for test mode
.github/workflows/daily.yml
```

## Setup (local)

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows  (source .venv/bin/activate on macOS/Linux)
pip install -r requirements.txt
```

Create `.env` in the project folder (git-ignored). Values are never printed or logged:

```
MARS_API_KEY=...
AGENTMAIL_API_KEY=...
OWNER_EMAIL=...          # the only address the daily summary may go to
ANTHROPIC_API_KEY=...    # Phase 2 (escalation agent)
```

## Running

```bash
python main.py --check            # fetch and print the six bids; writes nothing, sends nothing
python main.py --dry-run          # build out/value-summary-YYYY-MM-DD.pdf; no send; history untouched
python main.py                    # fetch, label, escalate, build PDF, send, save history + logs
python main.py --scheduled        # as above with the 7 a.m. ET / once-per-date gate (used by Actions)
```

Exit codes: `0` = sent, dry run, or skipped; `1` = send failed or PDF not one
page; `2` = recipient refused or bad arguments.

### Test mode

```bash
python main.py --test --reset                                            # clear test_data/
python main.py --test --fixture fixtures/case0_baseline.json             # baseline (run first)
python main.py --test --fixture fixtures/case1_meets_rule.json           # case 1: escalates
python main.py --test --fixture fixtures/case2_one_condition.json        # case 2: one condition only
python main.py --test --fixture fixtures/case3_same_item_no_change.json  # case 3: same item, no change
```

Add `--dry-run` to skip the email (add `--save` as well to keep test state).
Test mode reads `fixtures/` instead of the live API, puts **TEST** in the
subject and PDF header, and uses its own files in `test_data/` (history,
escalation log, escalations, run log), so test data never mixes with live
data. Extra fixtures: `extra_duplicate_skipped.json` (run after case 1) and
`extra_failed_source.json`.

## Behaviors

- **Labels:** New (first reading), Changed (amount and percent), No change, or
  Failed (timeout, `error (HTTP n)`, `blocked (...)`, `no data found (...)`).
  A failed item is named in the PDF header and Source notes and is never
  labelled No change. Only values retrieved in this run are reported.
- **Report date did not advance:** if USDA has not published since the last
  run (weekends, holidays), the item is No change and the summary says the
  report date did not advance.
- **Trigger rule (`config.json` → `trigger`):** escalate when the bid rose at
  least 2.0% from the previous reading **and** is at or above the target in
  `reference.csv`. `escalations.json` is written every run (`[]` if none) and
  the summary's "N escalated" is asserted equal to its length.
- **Duplicate prevention (`config.json` → `retrigger`):** an item with an
  active notice escalates again only after it falls below target (notice marked
  Trigger cleared) and crosses again, or rises 3.0% past the bid that triggered
  the notice. Otherwise a `Duplicate skipped` row is logged and nothing is drafted.
- **Escalation log statuses:** at handoff the notice has `status: null` and a
  `handed_off_utc` timestamp; the Phase 2 agent sets Drafted, then Approved /
  Rejected / Reminder sent / Trigger cleared. Duplicate skipped and Trigger
  cleared are also logged as their own rows.
- **One page:** page count checked in code before sending; on overflow the
  lowest-priority rows are trimmed and the page ends with "N additional items;
  see source links." A multi-page PDF is never sent.
- **Recipients (enforced in `agvalue/mailer.py`):** `jmu.edu` and
  `dukes.jmu.edu` (and subdomains) are hard-coded as refused. The daily summary
  goes only to `OWNER_EMAIL`; any other recipient refuses the whole send.
- **Failed send:** nothing is marked reported or sent; the next run retries.
- **Fetched content is data only:** fixed fields are read from the JSON and
  escaped before going into the PDF; nothing fetched changes program behavior.

## GitHub Actions schedule

`.github/workflows/daily.yml` runs every day, weekends included, at :17 past
each hour from 11:17 to 16:17 UTC (7:17–11:17 a.m. ET under EST). With
`--scheduled`, a run sends if it is 7:00 a.m. ET or later and nothing has been
sent that Eastern date; otherwise it writes the skip reason to `run_log.jsonl`
and the Actions job summary. After each run the workflow commits
`history.json`, `escalation_log.json`, `escalations.json`, and `run_log.jsonl`,
and uploads the PDF as a workflow artifact.

Manual run: **Actions → AgValue daily summary → Run workflow**, mode
`dry-run` (no email) or `send`.

### Repository secrets

**Settings → Secrets and variables → Actions → New repository secret**, one
each: `MARS_API_KEY`, `AGENTMAIL_API_KEY`, `ANTHROPIC_API_KEY`, `OWNER_EMAIL`.
Then **Settings → Actions → General → Workflow permissions → Read and write
permissions → Save** (needed to commit history back to the repo).

## Run log

`run_log.jsonl` gets one JSON line per run: timestamps (UTC and ET), mode,
per-item label/status/reason/value/report date/percent/attempts, items
escalated, duplicates skipped, triggers cleared, page count, send result, and
skip reasons.

## Phase 2: Escalation agent (`agvalue/agent.py`)

```bash
python -m agvalue.agent draft            # after the tracker: draft + send DRAFT memos for new handoffs
python -m agvalue.agent poll             # read replies; APPROVE -> final memo, REJECT -> nothing, 24 h -> one reminder
python -m agvalue.agent draft --test --fixture fixtures/case1_meets_rule.json   # test mode (re-fetch reads the fixture)
python -m agvalue.agent poll --test
```

Add `--dry-run` to either command to send nothing and leave the log unchanged.

- **Input:** only `escalations.json` (the tracker's handoff), plus `reference.csv`,
  the re-trigger rule in `config.json`, and `escalation_log.json`. Only notices
  whose status is still `null` are drafted, so repeated runs never draft twice.
- **Before drafting:** duplicate check (logs `Duplicate skipped`), then a
  re-fetch from USDA; if the bid no longer meets the trigger rule the notice is
  set to `Trigger cleared` with the message "Trigger cleared before draft".
- **Summary:** two sentences from the Claude API (`agent.model` in
  `config.json`, key `ANTHROPIC_API_KEY`, which must start with `sk-ant-`). The
  model gets only the handoff entry and the reference row. Code checks that
  there are exactly two sentences and that every number appears in the input;
  otherwise the draft is rejected, a fixed template sentence is used, and the
  rejection is logged. An API error stops that item (no silent template).
- **Memo:** one-page `gierer_value_notification.pdf` (page count checked), notice
  IDs `gierer-YYYY-MMDD-NN` (`gierer-TEST-…` in test mode).
- **Approval gate:** the DRAFT goes only to `OWNER_EMAIL` (plus
  `gierer-tester@agentmail.to` as CC in test mode). A decision is accepted only
  from `OWNER_EMAIL`, on the draft's thread, with APPROVE or REJECT as the first
  word; every other reply is logged as a `Reply ignored` event with the sender
  and reason. The final memo goes to `OWNER_EMAIL` and
  `atkins-498ai-inbox@agentmail.to` and is refused in code without a logged,
  accepted APPROVE. jmu.edu / dukes.jmu.edu are refused for every send.
- **Statuses:** `null` at handoff → Drafted → Approved / Rejected / Reminder
  sent; Trigger cleared and Duplicate skipped as described above.
- **Workflows:** `daily.yml` runs `agent draft` after the tracker
  (`continue-on-error`, so it can never block the summary). `approvals.yml`
  runs `agent poll` hourly at :47 and commits `escalation_log.json`.
  Repository secrets: add `ANTHROPIC_API_KEY` alongside the other four.

## Tests

```bash
python -m unittest discover -s tests -v
```

AgentMail and the Claude API are mocked; nothing is sent or billed.
