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

### Show which items already have a QR code

Feature. Putting a new code on an existing item, the search results do not say which items already have a code and which
still need one.

Code: [`Bind`](../client/src/ui/Bind.tsx).

### A reset link unlocks the account

Feature. An Admin who sends a reset link to a locked user must also tap **Unlock**. Sending the link should end the
lock.

Code: [`issue_reset_link`](../src/gear_tracker/accounts.py), [`Users`](../client/src/ui/Users.tsx).

### Reports straight from the menu

Feature. **Reports** is a page of three links. **Events** is already in the menu, and the other two take an extra tap.

**Considered:** drop the Reports page and its live counts; list **What is out** and **Needs repair** in the menu.

Code: [`Sections`](../client/src/ui/Sections.tsx), [`Reports`](../client/src/ui/Reports.tsx).

### No help for a forgotten password

Feature. A member who scans a sticker while signed out lands on the found-gear page, then **Sign in**. Neither screen
says what to do about a forgotten password. Only an Admin can make a reset link (FR-USR-12).

**Considered:**

- A line on the sign-in screen: ask an Admin for a reset link.
- A **Forgot password?** form that mails a reset link. Needs mail set up (FR-USR-15), a rate limit, and the same answer
  for a known and an unknown email.

### Weighing tests flake under load

Chore. `make check` failed once on `Weighing.test.tsx`, which test unknown; it passed on rerun.

**Considered:** about 400 runs under CPU load and parallel suites, and 35 with random timer delays: no failure. Next
time, keep the failing test's name and message.

### Upgrade Capacitor to 9

Chore. Not before 2026-12-30, when 9.0.0 is 30 days old (`.github/dependabot.yml` cooldown). Covers `@capacitor/cli`,
`core` and `ios`. Changes the iPhone app, so it needs an App Store release.

## Could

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

### An off-site sync can still empty the daily folder

Bug. `daily/` holds about 30 files and the sync's `--max-delete` is 40, so a wrong folder holding a fresh backup could
replace them all. The "backup from the last day" check stops only an empty folder.

**Considered:** lower `--max-delete` to 5.

**Won't because:** Google Drive keeps deleted files for 30 days, so they can be restored from there. A lower limit adds
little.

### Unused photo files are kept forever

Chore. Removing a photo or deleting its item leaves the file in `photos/`, and the off-site copy keeps it too.

**Considered:** `gear-backup` deletes files nothing has shown for 30 days, and the off-site copy becomes a sync. Built
on the local `archived/photo-cleanup` branch. Three reviews each found ways to lose photos. Still open there:

- A manual `gear-backup` with a short `--keep` deletes photos the nightly snapshots still show.
- After restoring an old snapshot, the next run deletes photos only the newer snapshots name.
- If `photos/` is missing or empty, the off-site job skips it and still reports a good copy.

**Won't because:** on 2026-12-12 the live server held 5 photos, 3 of them unused, about 2 MB. That is not worth a
nightly job that deletes files for good. Copy-only also means a mistake on the server cannot delete the off-site photos.
To erase a photo for privacy, delete its file by hand in both places.

Code: [`photos`](../src/gear_tracker/photos.py), [`backup`](../src/gear_tracker/backup.py).

### A stack line can pack more than it needs

Bug. On an event's page, a count typed above what a stack line still needs is checked out in full: a line needing 4
packs 9 if 9 is typed. `go()` sends the typed number unchecked.

**Considered:** cap it at what the line needs, or refuse with a message.

Code: [`PoolCheckout`](../client/src/ui/ReservationPage.tsx).

**Won't because:** people take spares, and the record should match what left the locker. More than is in stock is
already refused (FR-OUT-55).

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
