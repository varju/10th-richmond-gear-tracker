# Tasks

What is next. See [architecture.md](architecture.md) for how it is built, and [stories/](stories/) for how it is used.

**Delete tasks from this file as they are committed.** This file shrinks to nothing. It is not a changelog; git is the
changelog.

Tasks sit in priority bands, most urgent first:

- **Must:** a Scouter gets wrong data or is blocked, and it is likely to happen.
- **Should:** worth doing soon.
- **Could:** worth doing when there is time.
- **Won't:** accepted as a limitation. Says why.

Each task's text starts with its type: Bug, Feature or Chore. Sort a new task into its band when it is added.

---

## Must

## Should

### The server's today follows the machine's zone

Bug. `views.today` uses the process's `TZ`, which `compose.yaml` defaults to UTC. `_checked_in_from_today` and
`calendars.py` use America/Vancouver, as NFR-DATA-12 says. A server with `TZ` unset dates evening check-outs and pool
blockers a day ahead. The live server sets `TZ`, so it is not affected.

**Decided:** add `localtime.today(ms)` in the group's zone and use it in `views.today`'s callers,
`_checked_in_from_today`, `_over_stock_now` and `calendars.py`. `_over_stock_now` otherwise drops the warning on an
event's last evening.

Code: [`views.today`](../src/gear_tracker/views.py), [`localtime`](../src/gear_tracker/localtime.py).

### Weighing tests flake under load

Chore. `make check` failed once on `Weighing.test.tsx`, which test unknown; it passed on rerun.

**Considered:** about 400 runs under CPU load and parallel suites, and 35 with random timer delays: no failure. Next
time, keep the failing test's name and message.

### Upgrade Capacitor to 9

Chore. Not before 2026-12-30, when 9.0.0 is 30 days old (`.github/dependabot.yml` cooldown). Covers `@capacitor/cli`,
`core` and `ios`. Changes the iPhone app, so it needs an App Store release.

### Unused photo files are kept forever

Chore. Removing a photo or deleting its item leaves the file in `photos/`, and the off-site copy keeps it too. Test
uploads such as `01M1M5SNMMJSKCGN1FDSN4QVPT.jpg` stay in both.

**Decided:**

- A file is unused when no item shows it and none has for 30 days, matching the daily snapshots. A file the log never
  named counts from its file date.
- The nightly `gear-backup` deletes unused files after its snapshot.
- The off-site photos step becomes `rclone sync` with `--max-delete`, as `daily/` is. Update `docs/deploy.md` and its
  restore notes. The pluto job change is separate, outside this repo.
- A merged-away item shows no photos. An unmerge more than 30 days later brings it back with broken photos.

Code: [`photos`](../src/gear_tracker/photos.py), [`backup`](../src/gear_tracker/backup.py).

### A typed stack count outlives its use

Bug. On an event's page, a count typed into a stack line stays after it is used or stock changes. After a partial
check-out the box still offers the typed number, so a second tap packs more than the line needs. After stock runs out
and comes back, it offers a number no longer in, and **Check out** fails with an overdraw error.

**Decided:** clear the typed count after a check-out succeeds, and show at most min(still needed, in).

Code: [`PoolCheckout`](../client/src/ui/ReservationPage.tsx).

### A photo can be uploaded onto a deleted or merged item

Bug. `photos.already` refuses a deleted repair ticket but accepts an item that is deleted or merged away. A phone that
was offline during the merge gets a 200 and drops its copy, and no page shows the photo.

**Decided:** refuse it as a deleted ticket is refused, so the phone lists the photo as refused and keeps it.

Code: [`already`](../src/gear_tracker/photos.py).

## Could

### An off-site sync can still empty the daily folder

Bug. `docs/deploy.md` says "A wrong or empty folder cannot wipe the remote", but `daily/` holds about 30 files and
`--max-delete` is 40. The "backup from the last day" check stops an empty folder, not a wrong one holding a fresh
backup.

**Considered:** none yet.

### Two occurrences of one series on the same day can drop one

Bug. Rows are keyed on (feed_id, uid, starts), and a series' own occurrences share one uid, so an RDATE on the same day
as a rule instance, or a rule that repeats within a day, keeps only one row. Its end date may be the wrong one.

**Considered:** none yet.

Code: [`refresh_feed`](../src/gear_tracker/calendars.py).

### Native printing hides errors

Bug. The print plugin ignores the Boolean return from the system print-sheet presentation and discards the completion
handler's error. The React page already displays a rejected print promise, but the native side resolves even when the
print job reports an error. A synchronous refusal also has no explicit path to settle the call.

**Considered:** reject failed presentation and completion errors, while treating ordinary cancellation as dismissal.

Code: [Print plugin](../ios/App/App/MainViewController.swift), [client bridge](../client/src/lib/share.ts),
[error UI](../client/src/ui/Users.tsx).

### Link the Backups screen to the backup folder

Feature. The Backups screen names where the last off-site copy went, as text. Make it a link that opens the folder.

**Decided:**

- The copy job sends the link: `backup-sent` takes an optional `https` link and stores it with the destination. Without
  one, the screen shows plain text as now.
- `get_backups` returns the link. Add a requirement after FR-SET-20, and widen FR-MCP-68 if needed.
- The pluto cron job passing the link is a separate change, outside this repo.

Code: [`record_sent`](../src/gear_tracker/offsite.py), [`backup-sent`](../src/gear_tracker/cli.py),
[`SettingsBackups`](../client/src/ui/SettingsBackups.tsx).

### Send iPads to the app

Feature. The App Store has an iPad build, so offer it to iPads as to iPhones (NFR-DEP-12).

- `client/src/lib/install.ts`: `isIos()` also matches iPadOS Safari, which reports `Macintosh` with
  `maxTouchPoints > 1`. Replace `isIphone()` with one that is true for iPhone and iPad, not iPod.
- `InstallPrompt.tsx`: "There’s an iPhone app." becomes wording that fits both. Keep a test that an iPad with no link
  sees the home-screen hint.
- Say iPhone or iPad in NFR-DEP-12, the architecture install notes, the Scouter guide's "Install it", the
  `SettingsGroup.tsx` help text, `docs/deploy.md` and the `iphone_app_url` comment in `inventory.ts`. Fix the
  `iPhone app` regex in the finder test in `App.test.tsx`. Keep the field name.

### Tidy the desk inventory's filter bar

Feature. The desk **Inventory** screen opens with six labelled boxes reading "Any", two checkboxes, two buttons and a
row count before any gear shows.

**Considered:**

- The filters do not line up with the columns below, and two match no column (Shelf; Needs, where the table says Flags).
- Filters as part of the column headers, or the rarer ones (Shelf, Needs, Show retired) under one **More filters**, with
  set filters shown as removable chips.
- "188 rows" could say items, and sit with the table rather than above its header.
- **New item** and **Scan** float on the checkbox row; they could join the header or the actions.
- Files: `ItemTable.tsx`, `Filters.tsx`.

**Deferred because:** wants a design review first. Not urgent.

### QR code when adding a unit

Feature. Offer to put a QR code on a new unit straight away. It is the likely next step and seems to cost too many taps.

**Considered:**

- It is already two taps: **Add a unit**, then **Add QR code**. A prompt on the new unit's page is easier to spot but
  saves no taps.
- Fewer taps means opening the scanner straight after adding, with a way to skip, or a second "Add a unit and scan"
  button.
- Scanning an unassigned sticker and picking **Add a unit of…** already does both in one step.

**Deferred because:** waiting on more user testing.

### Compare with a past event

Feature. "What did I miss compared to event X?" Compare what is out for this event with a past one, to spot forgotten
gear.

**Considered:**

- **Compare with…** on an event's page lists what went out for the past event but not yet for this one, from the
  movement log by event name and dates.
- `compare_events` in `assistant.py`. Needs a requirement.
- Decided: compare a generic's units by count, not unit by unit. Other items are listed by name.

**Deferred because:** not given.

### Fewer buttons for beginners

Feature. Some Scouters only want to check gear in and out, and do not need the gear-management actions.

**Considered:**

- Tidy for everyone, not a mode or a role. Each screen keeps everyday actions in view; rare ones go under one **More…**,
  shut by default.
- Research plan: 1. count the live log's event types; 2. mark each item-page action everyday or rare; 3. watch two or
  three Scouters on a Friday night for what the log cannot show (searches, filters, screens opened and left, taps
  cancelled); 4. tidy. No tap tracking.
- Steps 1 and 2 are done (log from 2026-09-02 to 2026-11-02, 2,313 events):
  - One Admin made 95% of them, mostly setup: 1,075 field changes (home 288, category 236, name 179, merge 119, delete
    79, number and parent 122) and 788 created (479 items, 256 codes).
  - Users made 50 events in all, almost only check-outs (18) and QR codes (14).
  - Moves: 145 check-outs, 71 check-ins, 67 event corrections, 42 gear-list additions. Only 18 check-out runs (2 to 4
    within 10 s) suggest the scanner.
  - Rare: recount 8, photos 7, notes 5, cleaning 5.
  - Everyday on an item page: check out, check in, change event, add QR code. Rare: edit, recount, photos, notes, send
    home with, merge, several of these, single item, counted stack, duplicate, delete.

When analyzing data, note that the admin is a power user, and isn't representative of most users.

**Deferred because:** the log says little about Users yet. Watch two or three Scouters (step 3) before tidying.

### Better use of photos

Feature. Show a photo during check-out to confirm the right item, and use a lone photo as the item's thumbnail.

**Considered:** the offline copy carries one small thumbnail per item (the first photo unless one is picked; a unit
falls back to its generic's), shown on the scan card, the item page and the list. Needs FR-INV-11 reworded.

**Deferred because:** photos are online only (FR-INV-11), so a photo at check-out in a locker would mostly fail to load.

### Canoe trailer as storage

Feature. A canoe trailer is both storage and an item that can be checked out. Today its contents still show as in at the
yard when the trailer is out.

**Considered:** nothing yet beyond the question.

**Deferred because:** wait until the group has used pools for PFD bags.

### Drop the workbox-build glob override

Chore. `client/package.json` forces glob 14 on workbox-build to patch a minimatch ReDoS. Remove it once workbox-build
depends on glob 14 or later.

### Upgrade @testing-library/jest-dom to 8

Chore. Not before 2026-12-18, when 8.0.0 is 30 days old (`.github/dependabot.yml` cooldown). Dev only.

### Scanner may still stop reading

Bug. Re-aiming after an interruption shipped as a guess. If it happens again, long-press the viewfinder and screenshot
the diagnostics line. Suspects left: stuck focus or zoom, a frozen picture (native pause or heat), or an IndexedDB write
that never settles (`seen()` in plain mode, or `bindCode`).

**Considered:** re-trigger focus when nothing is read for a few seconds. Four review rounds on the local `scanner`
branch kept finding timing faults, so it was left out.

## Won't

### It's with us can take a unit from another event

Bug. An event's page offers **It's with us** for a single item packing another live event, and tapping it moves the item
to this event. The other event then shows it as not packed. Counted stacks packing a live event are not offered.

**Considered:** refuse a single item whose movement names a live reservation other than this one, as `unlinkedLots` does
for stacks, in the app and the assistant.

Code: [`claimable`](../client/src/lib/reservations.ts), [`link_out_to_reservation`](../src/gear_tracker/assistant.py).

**Won't because:** a check-out under a mistyped name makes its own one-day event (FR-RES-38), which the data cannot tell
from a real event the same day. Refusing one blocks the one-tap fix for the other.

### A calendar override moves only its own date

Bug. `RECURRENCE-ID;RANGE=THISANDFUTURE` moves only that one date. The later dates stay where they were.

**Considered:** shift every later occurrence by the override's offset.

Code: [`_occurrences`](../src/gear_tracker/calendars.py).

**Won't because:** rare in feeds.

### A busy database can leave a half-made join

Bug. `join` saves the account, its `created` event, the password and the session as separate statements. A busy database
after the account is saved leaves no password and no mail, and a retry says the account exists.

**Considered:** do the writes after hashing in one transaction, as `redeem` does, and send the mail after the commit.

Code: [`join`](../src/gear_tracker/accounts.py).

**Won't because:** needs a busy database at the moment someone joins.

### Assistant mail can go out before its transaction commits

Bug. `assistant._push` wraps `sync.accept`, so `_notify` runs before the outer `COMMIT`. A failed `COMMIT` leaves mail
about a rolled-back ticket.

**Considered:** none yet.

Code: [Assistant push](../src/gear_tracker/assistant.py), [Server push](../src/gear_tracker/sync.py).

**Won't because:** needs a failed commit; the harm is one stray email.

### A photo resend is accepted without checking who sent it

Bug. `photos.already()` treats a stored `photo_added` with the same id and entity as a retry, without comparing its
device with the uploader's. A device that sends another device's photo id is told it was saved, though only the first
file is kept.

**Considered:** refuse a stored id from another device, as push does.

Code: [Photo upload](../src/gear_tracker/photos.py).

**Won't because:** only a faulty or hand-made client sends another device's photo id.

### Check-out order on an event's gear list

Feature. Offer check-out order as a sort option on an event's gear list, which is now alphabetical.

**Considered:** a **Sort** switch on the event page, Name or Checked out, remembered per phone.

**Deferred because:** wait until someone asks for it.
