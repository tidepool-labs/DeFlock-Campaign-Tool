# Console pages: a short phone guide

One entry per page of the records console, in the order of its menu (the menu is read from the running console, not from this text). Links are console paths: open them on the console, not on GitHub. Checked against main `81097c708038` (it includes the Home "System" line, PR #1771, and the Backups section of System health, PR #1770). It names no record, person, address or private path.

## How to read any page

- **unknown**: a figure or time could not be worked out. It is never shown as `0`, "ok" or "fresh". Home counts, the Home System line and Data age use it.
- **unavailable**: the page tried to read its source and could not (missing, wrong format, unreadable). It says which source and gives a short code. An unavailable list is never an empty list.
- **not configured on this console**: the console was started without the option this page needs, so nothing was read. The data is not wrong; the operator must start the console with the option. Some pages say "needs configuration" or "not given to the console" instead.
- **Buttons only record.** The hosted phone console (`--export-root`) sends no mail, publishes nothing and runs nothing. Every decision button (Approve, Reject, Save edit, Confirm, Veto and the like) writes the decision to the decision journal (`--decisions-dir`); the next records run applies it. Two things are not decision buttons: the Timeline "Show" button only filters the view and writes nothing, and the agency page's manual-event form (below) appends to its own journal. Until a decision is applied the row says "pending apply", and the Decisions page shows the outcome. Approve always needs G's pasted detached signature; signing in alone never approves. Without `--decisions-dir` the decision buttons are refused (a hosted page can still show a button or form, but saving it fails with the "View only" page, code `read_only_export` under Technical details). The only hosted write that works without `--decisions-dir` is the manual event, and only when `--manual-events` is given.
- **Data age** (top of every page): when the export was made, with "STALE" if it is older than 13 hours or a newer run has finished. Each export page footer names the run and export.
- **Sources**: the *export* is the pinned copy served by `--export-root` (run outputs, ledger copy, queue, packets, public updates). The *run report* is `--run-report`, a path ending in `run-report.json`; the `reports` and `alerts` folders beside it are read too. The *analysis root* is `--analysis-root`. Timer state is read live from the host unless `--no-system`.

## The menu

Every page, Home and Approve included, has the same bottom bar: Home, Agencies, Approve, Findings and System. System opens the other pages in three groups (Requests and drafts, Research and updates, System), each named by the heading it opens on.

### [Home](/)
Home starts with the approval-anchor status and [Needs you](/#decide). Then it shows overdue requests, the next 7 days, requests waiting on agencies, and the campaign timeline. More detail holds the last run and drafts overview. Home links are read-only; none records an approval.

### [Approve](/approve)
Home links here for mail drafts ready for review, most overdue first. Routine email matches are not part of Home's decision list. Other decisions, including update packets and public status lines, still open their own review pages. If a source is unavailable, Home's total says "unknown", never 0.

### [Agencies](/board)
Every request for every agency, with filters, then one page per agency ([agency page](/agency?agency=AGENCY_ID)) with refusals, stated retention and message ties. A request whose last letter leaves nothing to do but wait (we wrote, or they confirmed it) is "Waiting for them" here, on Home and on Oversight; one whose next step is work, such as checking what they sent, is "Waiting for us". Each request ends with one Technical details box (how the dates were worked out, the last report, where each event came from) for checking. Source: export timeline, received items and retention table.
Button: "Wrong request", on an agency page only when decisions are on; it queues a replacement for review and changes nothing until signed and applied at the next run. Link: "Add a call or note", on every agency request; it opens a form (What happened, When, What was said or found, and a folded field to replace an earlier note) with a "Save note" button. It needs `--manual-events DIR` (a private directory) and does not need `--decisions-dir`: saving appends at once to that separate manual-event journal. Nothing is sent or published, and the event shows on the agency timeline only after the next data refresh. Without `--manual-events` the hosted console refuses the save.

### [Calendar](/calendar)
One task box first: past-due deadlines, else what is due today, else the next date, with one "Open <agency>" button when the date belongs to a request. Then the dates in plain words, grouped Past due, Today, Coming up and Earlier (a request with two passed dates says on each row which one it is: "Answer date set by law" or "Date they gave us"; each with a collapsed Details box saying in words why the date is there, how sure we are of it and the request's reference; the date type and source stay in the .ics file, and the command-line listing prints the planner's wording too), then the month grid and a download link for calendar apps (.ics, unchanged). Run id, legend and source notes sit under Run details. Source: export; `--meetings-dir` adds meetings.
Buttons: "Open <agency>" (a link; month arrows are links). Dates are not legal deadlines.

### [What happened](/timeline)
"What happened": every agency's events, newest first, 100 per page, in plain words (when, what happened, agency and request). One task box first: how many open requests are past due on our records, with one "See past-due requests" button (or "Open <agency>" when one agency is chosen); "Which deadlines passed" lists them in a collapsed box with the not-a-legal-finding caveat; a request whose answer date we do not know is named in its own short list there, never as a passed deadline. A person's own words show for calls and notes; machine sentences do not. An extension our tracker recorded reads "Notice date not known", with the latest reply date given as our own count. Run id, legend, date-basis codes and the raw overdue marks sit under Run details. Source: the pinned run's timeline in the export.
Button: "Show", in the collapsed "Pick an agency, type or month" box, only applies the filters (a read). Needs nothing extra.

### [Documents](/documents)
Received documents per office, one folded block each ([one office](/documents?agency=AGENCY_ID)): each document as one plain line (what, when, request, each date it gives, with or without a request and in its own words when we could not read them as a date, pages, whether its text is checked and was scanned, which of our questions it answers), the download links they sent (listed, never opened), what they answered, and possible findings (a lead is a reason to ask, not proof; strongest first). Ids, codes, the full tables and the line each date was read from stay in each block's Technical details. A document opens a detail page by the first 12 characters of its hash ([document](/document?id=DOCUMENT_PREFIX)), in plain words (AGE-3184): the heading says what it is and who sent it ("Records from Alpha pd", "A refusal from Beta so"), one task box says whether its text can be used ("Its text is ready to use", "It is waiting to be read", "2 scanned pages to check") with when it came, the request and the page count, and one Check scanned pages button only while its pages wait for a check (or, for a scanned document, while the list of pages to check is cut short in the export or cannot be read, which the box also says; for a document whose own text waits, Check pages); then its scanned pages folded (page, easy or hard to read, checked or not), which of our questions it answers per request, when its download link stops working, and the findings that cite it (these need `--analysis-root`). A source that cannot be read says so, never "none". The hash, ids, the file's type, size and when it was first saved, each step of this one document with its state and, when it did not finish, its reason, OCR bands and the old tables are under Technical details. A quoted page opens at [one page](/page?doc=DOCUMENT_PREFIX&p=2) in the same words (AGE-3184): "Page 2 of a document from Alpha pd", whether its text can be relied on ("Its text came straight from the file", "Its scanned text is not checked yet", "The model corrected its scanned text"), the page text as received, and what quotes it ("A fact: Retention", "A deadline: Nov 30, 2026"); one Check scanned pages button only while that scanned page waits; a page not copied to this console says why in words. Source: export. Buttons: one, Check scanned pages (to /ocr-review), only while a document waits for a check; it reads Check pages when one of them has its own text.

### [Settings](/settings)
Read-only, in plain words: one line that nothing can be sent from here, whether approvals take effect, the email Drafts folder, that the reminder settings cannot be shown here, and the public-update and packet switches. File names, commands and the time zone sit under each section's collapsed Technical details; the pinned run and approval-check wording under Run details. Source: export. Buttons: none.

## More

### [Oversight](/motion)
Every open request on one page (AGE-6489). Six counts first: open requests, past due, waiting on agencies, on the team and on you, and the next answer due. Then the requests as chips in six stage columns (Not sent, Asked, Acknowledged, Followed up, Answered, Records in), coloured by who each one waits on, with a warning mark when past due; a stage the page does not know gets its own "Stage not known" list. Below: the next 14 days (answer dates and dates agencies gave us), who the requests wait on, the latest events and the to-dos. The counts use the Agencies page's own rules, so both pages agree for one records update. A request with no date on record says "no dates on record yet"; a to-do for a draft already decided, or on hold, says so. On a phone it is one column. Source: export timeline and queue. Buttons: none.

### [What needs attention](/oversight)
What needs attention, in plain words: one task box with one main button (Approve letters, else See past-due requests, else See requests waiting on you), then folded lists with their counts first: letters to approve, requests waiting on you, past due, stuck on our side for 3 days or more, download links that expire soon, how the system is doing and portals. A list whose source cannot be read says "not known", never 0. Run ids and codes sit under Technical details. Source: run report and export. Buttons: none.

### [Public updates](/public-updates)
The auto-post switch and each status line (proposed, holding, posted, retracted, refused). Source: export public-update file.
Buttons: Turn auto-post OFF, Kill switch, Undo or Veto a line, Record line approval (G's signature). Each is recorded and takes effect at the next records run; turning it ON is only by G's signature elsewhere.

### [Update packets](/packets)
Update packets awaiting G, with the exact text to sign. Source: export packets file.
Buttons: Approve (pasted signature) and Reject (reason). Recorded only; nothing is sent, published or written to the site.

### [Check scanned pages](/ocr-review)
Pages whose text a person must compare with the original, scanned ones and pages of files with their own text; one page at `/ocr-review?id=`. Source: export OCR file.
Headline "Check scanned pages" (its System menu name), one task box ("N pages to check" with one button to the first
waiting page, most cited first), then each page named by who sent it and when. Item ids, file hashes, confidence bands
and raw times sit under Technical details.
Buttons: Confirm this page (after ticking that you compared it) and Reject this page; applied at the next records run. Needs `--export-root` plus `--decisions-dir`, else read-only.

### [Review findings](/findings/review)
Findings held for a human review, with cited facts and the exact text to sign; the model check shown is not a human review. Source: analysis root.
Buttons: Record approval (signature) and Record rejection (reason), applied at the next analysis run. Needs `--analysis-root` (else "needs configuration") and, for the buttons, `--export-root` plus `--decisions-dir`.

### [Automation](/automation)
Whether the jobs that run on their own are working, in plain words (AGE-3184). One task box: "Everything is working" or "3 things need a look", the last update in one sentence (the same sentence as Run history) and one "See the last update" button to [that run](/run?id=RUN_ID) ("See all updates" when the report cannot be read). Below it, each problem in one sentence (a job not set up, turned off, failed or skipped; a service not running; a step of the last update that failed or warned, with later skipped steps as one count; what waits for G; each saved health warning; summary messages that could not be sent). Saved health warnings that cannot be read count as a problem, so the page never says "Everything is working" without them. Every job and service with its state and last and next run time is folded under "All automatic jobs". Unit names, codes, the run id, stage evidence and the old tables are under Technical details; substeps the report does not list stay "unknown" there. Source: run report and host timers. Buttons: none besides that one link. Needs `--run-report`; `--timer-unit` adds timers; `--no-system` leaves unit state unknown.

### [Jobs](/jobs)
Every job that runs on its own, in plain words (AGE-3184): one task box ("Every job worked last time", "3 things need a look" or "The job list could not be found"), then one line per job with a plain name ("Scheduled update", "New mail trigger"; an unknown unit reads as words), its state in words ("Worked last time", "Failed last time", "Turned off", "Not set up", "Not confirmed") and when it last ran and runs next, jobs that need a look first. "Website and code checks" lists each online check as Passed, Failed or Not known with when it was last checked, or says "Not set up on this console." / "These could not be checked right now." Unit names, systemd states, results and the GitHub Actions table are under Technical details. Buttons: none; nothing starts or stops. `--timer-unit` adds jobs.

### [Next steps](/next-steps)
Suggested social posts, site updates and agency follow-ups with the reason and exact wording. Source: export queue.
Buttons: Approve (pasted signature) and Deny (reason). Approving records the decision only; nothing is posted, published, edited or sent.

### [Run history](/runs)
The newest 30 finished runs: start (Pacific time), trigger, state, duration, stage chips and error codes. Source: the `reports` folder beside `--run-report`. Buttons: none, only Details links to [one run](/run?id=RUN_ID), which explains each stage in plain words. Without the option: "not configured on this console".

### [System health](/health)
A verdict (worst of stop, warn, unknown, ok), the pipeline checks, open alerts, a Backups section, free disk and whether the export matches the newest run. Source: run report, its `alerts` folder, the export and disk; Backups reads the last row that the unit of the daily backup wrote and how the unit's last run ended. Buttons: none. Needs `--run-report`; `--analysis-root` adds the analysis check; `--backup-alerts-dir` fills Backups (without it Backups is listed as not set up under "What is wrong"; so is a run that failed, has gaps, has no result yet, is older than 36 hours or cannot be read); `--no-system` makes disk readings "unavailable".

### [Draft history](/drafts)
Every approval-queue draft in every state, newest change first, in plain words: the agency (the row's link), what the letter is (a plain letter says only its state: every row is a letter), whether it is decided, and when it was written and last changed (Pacific); a message to match to a request reads "A message to match" (several alike: "N messages to match", each linked as Message 1..N), with no agency line while its agency is not known, since that is what matching finds; a decided one keeps its kind's words. The box at the top counts the letters not decided yet and, apart from them, the messages still to match to a request, with one button that lists only those ([not decided](/drafts?state=pending)); filter by state, agency or kind of letter. Request references and version numbers sit under Technical details. No body, no controls. Source: export queue. A draft opens in the [review page](/review?id=DRAFT_ID) with its full text and Save edit, Approve and Reject with reason (recorded only; read-only without decisions).

### [Decisions](/decisions)
Every decision this console recorded, newest first, one line each in plain words: when, what, which item, and whether it took effect ("Done", "Waiting for the next records update", "Not done yet", "Not used. <why>" or "Not known yet"). One task box first: a refused decision is named with its reason and one "Open the <item>" button; else how many are waiting; "All done" only when every one took effect. Source: the decision journal and the export's apply results; the model's actor/job and the export stamp sit in collapsed boxes. Buttons: none. Without `--decisions-dir`: "Not turned on" (Technical: "not configured on this console").

### [Findings](/findings)
Every finding in every review state, never marked publishable. The top box counts the findings waiting for G and links to Review findings; each finding opens on demand; counts by state and hold sit under "About this data". Source: analysis root. Buttons: none. Without `--analysis-root`: "not configured on this console".

## Which option each page needs

| Option | Pages |
| --- | --- |
| `--export-root` | all hosted pages (the pinned export) |
| `--decisions-dir` | every decision button (not the manual-event form); Decisions |
| `--run-report` | Run history, System health, Automation, What needs attention, Home System line |
| `--analysis-root` | Findings, Review findings, Documents citing findings, Home line |
| `--public-origin`, `--access-config`, `--access-keys` | hosted decisions behind Access |
| `--meetings-dir` | Calendar meetings |
| `--manual-events` | the agency page's "Add a call or note" form and its "Save note" button (works without `--decisions-dir`) |
| `--timer-unit`, `--no-system` | Jobs, Automation, Health disk |
| `--backup-alerts-dir` | System health, Backups |

## Where the addresses are

`campaign_tool/records/console_pages.py` has one row per address: the function that answers it, what may stand around the address (a query or not), and its words if it is one of the later entries of the menu. The console, the go-live rehearsal and the anonymous sweep (`console_edge_smoke`) read that table; an address without a row is "Not found". To add a page, add its row, its address to the hand-written list in `tests/records/test_console_export_reads.py` (and, unless it takes a query and nothing else, to the lists at the top of `tests/records/test_console_pages.py`), an entry in this guide and, if it has menu words, its heading to `rehearse_console.py`. The buttons (POST) are not in the table.
