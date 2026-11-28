# Tasks

What is next. See [architecture.md](architecture.md) for how it is built, and [stories/](stories/) for how it is used.

**Delete tasks from this file as they are committed.** This file shrinks to nothing. It is not a changelog; git is the
changelog.

---

## Scanner stops reading with the camera live

Once in the iPhone app, the scan screen showed a live picture but read no codes. Home, then Scan again, fixed it. What
came before is not known; no way to reproduce it yet.

The app scans natively (`ios/App/App/ScannerPlugin.swift`), so the web scanner's suspects do not apply. A code read
found no clear cause. Suspects, most likely first:

1. Focus or zoom stuck: `configure()` limits autofocus to near, and `aim()` zooms up to 3x. A fresh start re-aims, which
   fits Home then Scan fixing it.
2. The picture was frozen, not live: a native pause, or a heat interruption.
3. A stale `rectOfInterest`, if `aim()` ran during an interruption and nothing re-aimed after.
4. An IndexedDB write that never settles: `seen()` in plain mode, or `bindCode` in Scan new code, where `bound.current`
   then drops every code.

**Next:** when it happens again, long-press the viewfinder to show the diagnostics line, and screenshot it before
leaving the screen.

**Considered:** re-run `aim()` on resume and when an interruption ends, and re-trigger focus when nothing is read for a
few seconds. A guess until the diagnostics say which.

## Two tabs pulling at once

Tabs on one device share the database. If two pull or bootstrap at the same time, one can delete rows the other just
pulled, or fold an old event into the snapshot twice (`receive`, `bootstrap` and `trim` in `client/src/lib/store.ts`).
Web only: the iPhone app has one web view.

**Considered:** note the stored cursor and `log_id` when the request starts; in the write transaction, drop the response
if either changed. Tried on the dropped `tab-sync` work, where it was small.

## An untouched edit form reports unsaved changes

Leaving an **Edit item** form with no changes can ask about unsaved changes once the screen has updated. The form
compares `category_ids` and the weight fields by reference, and `categoriesOf` returns a new array each time (`EditItem`
in `client/src/ui/ItemPage.tsx`).

**Considered:** compare them by value.

## Folds stay shut across some searches

A fold shut during one search stays shut in a different search that starts with the same letter. `useFolds`
(`client/src/ui/folds.ts`) compares each query with the one that started the run, often a single letter.

**Considered:** compare with the query in force when the fold was set, or with the previous query.

**Deferred because:** low priority; the fold only needs reopening.

## Tidy the desk inventory's filter bar

The desk **Inventory** screen opens with six labelled boxes reading "Any", two checkboxes, two buttons and a row count
before any gear shows.

**Considered:**

- The filters do not line up with the columns below, and two match no column (Shelf; Needs, where the table says Flags).
- Filters as part of the column headers, or the rarer ones (Shelf, Needs, Show retired) under one **More filters**, with
  set filters shown as removable chips.
- "188 rows" could say items, and sit with the table rather than above its header.
- **New item** and **Scan** float on the checkbox row; they could join the header or the actions.
- Files: `ItemTable.tsx`, `Filters.tsx`.

**Deferred because:** wants a design review first. Not urgent.

## Send iPads to the app

Once the App Store has an iPad build, offer it to iPads as to iPhones (NFR-DEP-12). Not before: an iPad sent to the
iPhone-only build loses the Add to Home Screen hint.

- `client/src/lib/install.ts`: `isIos()` also matches iPadOS Safari, which reports `Macintosh` with
  `maxTouchPoints > 1`. Replace `isIphone()` with one that is true for iPhone and iPad, not iPod.
- `InstallPrompt.tsx`: "There’s an iPhone app." becomes wording that fits both. Keep a test that an iPad with no link
  sees the home-screen hint.
- Say iPhone or iPad in NFR-DEP-12, the architecture install notes, the Scouter guide's "Install it", the
  `SettingsGroup.tsx` help text, `docs/deploy.md` and the `iphone_app_url` comment in `inventory.ts`. Fix the
  `iPhone app` regex in the finder test in `App.test.tsx`. Keep the field name.

## Canoe trailer as storage

A canoe trailer is both storage and an item that can be checked out. Today its contents still show as in at the yard
when the trailer is out.

**Considered:** nothing yet beyond the question.

**Deferred because:** wait until the group has used pools for PFD bags.

## QR code when adding a unit

Offer to put a QR code on a new unit straight away. It is the likely next step and seems to cost too many taps.

**Considered:**

- It is already two taps: **Add a unit**, then **Add QR code**. A prompt on the new unit's page is easier to spot but
  saves no taps.
- Fewer taps means opening the scanner straight after adding, with a way to skip, or a second "Add a unit and scan"
  button.
- Scanning an unassigned sticker and picking **Add a unit of…** already does both in one step.

**Deferred because:** waiting on more user testing.

## Compare with a past event

"What did I miss compared to event X?" Compare what is out for this event with a past one, to spot forgotten gear.

**Considered:**

- **Compare with…** on an event's page lists what went out for the past event but not yet for this one, from the
  movement log by event name and dates.
- `compare_events` in `assistant.py`. Needs a requirement.
- Open question: compare a generic's units by count, or unit by unit.

**Deferred because:** not given.

## Check-out order on an event's gear list

Offer check-out order as a sort option on an event's gear list, which is now alphabetical.

**Considered:** a **Sort** switch on the event page, Name or Checked out, remembered per phone.

**Deferred because:** wait until someone asks for it.

## Fewer buttons for beginners

Some Scouters only want to check gear in and out, and do not need the gear-management actions.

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

## Better use of photos

Show a photo during check-out to confirm the right item, and use a lone photo as the item's thumbnail.

**Considered:** the offline copy carries one small thumbnail per item (the first photo unless one is picked; a unit
falls back to its generic's), shown on the scan card, the item page and the list. Needs FR-INV-11 reworded.

**Deferred because:** photos are online only (FR-INV-11), so a photo at check-out in a locker would mostly fail to load.

## Drop the workbox-build glob override

`client/package.json` forces glob 14 on workbox-build to patch a minimatch ReDoS. Remove it once workbox-build depends
on glob 14 or later.

--

# Codex Sol 6.1 review notes

Reviewed November 28, 2026 at commit `23c486f28ed1ba720a0412316b4c44e4cd8eaa3c` in the Gear Tracker checkout. Scope
covers `client/src`, `ios/App`, and `src/gear_tracker`. Tests, migrations, and project documentation supplied context.
The findings are ordered by severity, with P1 for data integrity, access, or recovery failures, P2 for significant
feature failures, and P3 for smaller defects.

## P1

### 1. Late offline edits can leave a device permanently out of step with the server

The server replays the full entity history in effective-time order. The client starts from the materialized bootstrap
snapshot and sorts only the events received after that snapshot. A phone can upload an older edit after another device
bootstrapped with a newer edit. The server keeps the newer value while the second device applies the older value on top
and advances its cursor. Recomputing from the same snapshot preserves the discrepancy. An isolated IndexedDB check
produced exactly this result. Include a way for pull to refresh affected entities when an event precedes their snapshot
history, while preserving the device's optimistic edits. [Client snapshot and receive](client/src/lib/store.ts:434),
[client replay](client/src/lib/replay.ts:312), [server entity replay](src/gear_tracker/derived.py:13)

### 2. A restored database can reuse cursors and silently strand stale device state

A restore preserves `log_id`. Pull detects it only while a device's cursor is ahead of the restored log. If new writes
have already reused that sequence, the server accepts the cursor and skips the replacement events at or below it. The
device can keep records from the abandoned history or miss new ones. In a temporary database I restored, wrote back to
the old cursor, and received a successful empty page from pull while the server held a different item name. Rotate the
log generation as part of restore, or bind cursors to the event that occupied the sequence.
[Log checks](src/gear_tracker/sync.py:383), [restore procedure](docs/deploy.md:302)

### 3. Concurrent pool returns can create inventory

Both replay implementations credit the full return count to `pool_in`, even when a prior return has exhausted the
holder's balance and there is no missing stock to clear. Two devices can legitimately see the same balance before either
syncs. In a replay check, returning a two-unit checkout twice left four units owned and in. Checkout has a related
accounting error when concurrent checkouts overdraw the same stock. It floors the incoming balance at zero and credits
the full outgoing amount, also increasing owned stock. Preserve the inventory total in replay and surface unresolved
quantities when movements exceed the stock they can account for.
[Python checkout and return](src/gear_tracker/replay.py:387), [TypeScript return](client/src/lib/replay.ts:538),
[owned count](client/src/lib/inventory.ts:206)

### 4. Temporary server failures can permanently remove offline work from the send queue

Push catches any unexpected exception and emits a per-event rejection. The client interprets that as final, removes the
optimistic effect, and stops sending the event. SQLite lock contention can take that path. The same catch covers
failures after the append has committed, so the response can also say that a stored event failed. Use a retryable status
for infrastructure failures, preserve idempotency on resend, and separate committed acceptance from notification and
other follow-up work. [Server push](src/gear_tracker/sync.py:121),
[client outcome handling](client/src/lib/store.ts:357), [database timeout](src/gear_tracker/db.py:13)

### 5. Two devices can both get confirmation that they bound the same sticker

Push checks whether the code is unbound before the append starts its write transaction. Two concurrent requests can both
read the same unbound state and both commit. Replay picks a binding in effective-time order, leaving one client with a
successful confirmation for a sticker that opens the other item. The same ordering gap affects other state-dependent
checks, including whether someone else has touched a ticket being deleted. Run the check and append under the same write
transaction. [Push ordering](src/gear_tracker/sync.py:121), [binding rules](src/gear_tracker/sync.py:298),
[append transaction](src/gear_tracker/events.py:745)

### 6. Concurrent server writes can lose valid events to sequence ordering

`append_server` allocates a sequence number before opening the append transaction. A second request can allocate and
commit a higher sequence while the first is between those operations, causing append to reject the first as out of
order. Found reports and other server-originated writes use this path. Assistant calls sharing one device ID have the
same gap around batch sequence reservation, and a partially accepted batch can report the whole tool call as failed.
Allocate and append under the same transaction, with an explicit atomicity policy for assistant operations that write
several events. [Server allocation](src/gear_tracker/events.py:812), [sequence check](src/gear_tracker/events.py:755),
[assistant allocation and push](src/gear_tracker/assistant.py:162)

### 7. An Admin can delete a counted stack while gear is still checked out

The Edit item screen and the delete action both check `status === "out"`. Pools keep status `in` and track holders
separately. An Admin can therefore delete a stack with an outstanding loan and no missing units, removing the item and
return path from the app while the loan remains in history. The assistant already checks the holder counts. Apply the
same rule to the UI, client action, and server delete validation. [Delete control](client/src/ui/ItemPage.tsx:682),
[delete action](client/src/lib/actions.ts:335), [pool state](client/src/lib/replay.ts:335),
[assistant guard](src/gear_tracker/assistant.py:1231)

### 8. Event validation accepts malformed fields that can break synced screens

Known fields that readers assume are strings, including item and category names, can enter the log with incompatible
types. Item creation validates a handful of pool and weight fields, category creation has no payload schema, and most
field changes accept arbitrary values. Those records reach every device, where code such as the category sort calls
string methods directly. Validate known fields by entity and event type before append while keeping the permission to
carry unknown fields for compatibility. [Creation validation](src/gear_tracker/events.py:350),
[field-change validation](src/gear_tracker/events.py:443), [category reader](client/src/lib/inventory.ts:133)

### 9. Exported unit numbers bypass spreadsheet formula escaping

Unit numbers are free text, but the CSV exporter writes them directly while escaping other text fields. A formula-like
unit label can therefore be interpreted as a formula when someone opens the inventory export in a spreadsheet. Apply the
existing cell-escaping policy to free-text unit numbers and verify that export and import round-trip the literal value.
[CSV escaping and row](src/gear_tracker/inventory_csv.py:67), [unescaped number](src/gear_tracker/inventory_csv.py:126),
[unit number input](client/src/ui/ItemPage.tsx:1311)

### 10. Backup can report success while taking a copy of an empty database

SQLite opens a missing source path in create mode. Its integrity check accepts the new empty database, so the backup
command publishes a valid-looking archive and runs retention pruning. I confirmed that passing a missing source in an
isolated directory created both the empty database and an archive. Open the source with SQLite's read-only mode and
check for the application schema before publishing or pruning. [Backup source open](src/gear_tracker/backup.py:56),
[archive and prune](src/gear_tracker/backup.py:75)

### 11. Password recovery can leave older credentials usable

Sign-in reads and verifies a hash before session creation. If a reset replaces the hash and revokes existing sessions
during that interval, the earlier sign-in can still issue a new session. Separately, redemption spends only the
presented reset link. Other unused links for the account remain valid after the password changes. Finalize sign-in under
a transaction that confirms the credential version, and invalidate outstanding password-setting links when recovery
succeeds. [Sign-in verification](src/gear_tracker/accounts.py:499),
[reset transaction](src/gear_tracker/accounts.py:565), [reset issuance](src/gear_tracker/accounts.py:705)

## P2

### 12. A stale tab can rewind shared sync state

Each tab has an in-memory copy of the cursor, snapshot, and event set. `receive` writes its response cursor without
checking the persisted cursor, and `bootstrap` and `trim` select events from the tab's in-memory copy while changing the
shared IndexedDB snapshot. I confirmed that applying a slower empty response rewound the stored cursor from 2 to 0. A
stale bootstrap or trim can also pair a snapshot with the wrong event set. The project task list already tracks this.
Check the persisted request position inside the write transaction, and use the persisted event set for snapshot changes.
[Receive and trim](client/src/lib/store.ts:434), [request cursor](client/src/lib/sync.ts:125),
[existing task](docs/tasks.md:23)

### 13. Signing in as someone else can retire the previous account's pending records

The server can revoke a session while it still has unsent work. Sync clears the invalid token and retains the
device-wide queue. Signing in as another user then sends the previous user's records with the new token. The server
correctly refuses the actor mismatch, but the client marks the records permanently rejected. Scope pending uploads to
their originating account so the original user can resume sending them after signing back in.
[Pending queue](client/src/lib/store.ts:177), [sign-in](client/src/ui/SignIn.tsx:22),
[sync and credential clearing](client/src/lib/sync.ts:16), [actor check](src/gear_tracker/sync.py:116)

### 14. A refused photo disappears without telling the person who added it

The client keeps the queued bytes as the only upload copy, but on a permanent HTTP refusal it logs to the console,
deletes the queue entry, and increments the sent counter. The photo then disappears from the waiting count with no
visible failure. This can happen when a picture remains larger than the server limit after local fallback or when a
ticket was removed while the device was offline. Validate size before queuing where possible and keep a visible
failed-upload state with an explicit dismissal. [Photo queue](client/src/lib/photos.ts:53),
[upload refusal](client/src/lib/photos.ts:78), [waiting indicator](client/src/ui/Photos.tsx:206)

### 15. Photo IDs are global on disk and only checked for duplicates per entity

Upload idempotency checks the target entity's current photo list, but all items and tickets write to the same directory
keyed by photo ID and extension. Reuse of an ID on another entity can replace existing bytes or create two files that
the read path cannot distinguish. Reusing an ID after a removal also bypasses the current-list test. Keep a global,
durable association between photo ID, owner entity, and content type, and make file publication safe across retries.
[File lookup and save](src/gear_tracker/photos.py:27), [per-entity duplicate check](src/gear_tracker/photos.py:69)

### 16. Recurring events with a time-zone ID can abort calendar refresh

The recurrence parser builds a new `DTSTART` line from the encoded value and drops its `TZID` parameter. It then
compares the resulting naive recurrence against aware bounds. A local weekly event with `COUNT` raised `TypeError` in a
direct parser check, and that exception escapes `refresh_feed` and stops the rest of `refresh_all`. A UTC `UNTIL`
variant fell back to its first occurrence in the same check. Give the recurrence parser the original aware start and
isolate errors per feed. [Recurrence construction](src/gear_tracker/calendars.py:238),
[feed error handling](src/gear_tracker/calendars.py:129), [refresh loop](src/gear_tracker/calendars.py:160)

### 17. Reservation capacity treats separate dates as simultaneous demand

Both conflict implementations add every reservation that intersects the draft, even if those reservations never overlap
each other. With two stoves, a new five-day reservation for one is refused when one existing booking uses a stove on the
first two days and another uses one on the last two. The corrected check should compare peak simultaneous demand over
the draft window and name the bookings contributing to a real shortage. The Python check returned both existing bookings
for this case. [Client conflict calculation](client/src/lib/reservations.ts:126),
[server conflict calculation](src/gear_tracker/conflicts.py:43), [form save gate](client/src/ui/ReservationForm.tsx:119)

### 18. Stock check attributes a merged sticker to the obsolete record

Stock check reads a sticker's raw item ID. Old stickers are intentionally left pointing at a merged record, with normal
Scan following the merge. Stock check can mark that obsolete record as seen or misplaced while still reporting the
inventory survivor as unseen. Resolve the bound ID before looking up, recording, or clearing the sighting.
[Stock-check scan](client/src/ui/StockCheck.tsx:139), [normal scan resolution](client/src/ui/Scan.tsx:113),
[Unseen list](client/src/lib/stockcheck.ts:38)

### 19. Close-together sightings can replace each other

Recording a sighting computes the full stock-check value from the in-memory copy and then writes it asynchronously. The
scanner does not wait for an earlier sighting to settle. Two callbacks can read the same list, write different
additions, and leave only the second in IndexedDB. Append a sighting against the current value under an IndexedDB
transaction and verify that the check is still the one that produced the scan.
[Sighting and scanner callback](client/src/ui/StockCheck.tsx:153), [metadata transaction](client/src/lib/store.ts:236)

### 20. Saving an item edit can undo another device's changes to untouched fields

The form keeps the draft from when editing began and submits every field. `updateItem` compares that complete draft with
current synced state. If another device changes the shelf while this person edits only the description, the older shelf
value is sent as a new edit. The same form can also report an untouched draft as dirty after a render that recreates its
category array, as the project task list notes. Compare the draft by value against its original form values and submit
only the fields the person actually changed. [Initial values](client/src/ui/ItemPage.tsx:158),
[dirty check and save](client/src/ui/ItemPage.tsx:1241), [event generation](client/src/lib/actions.ts:88)

### 21. CSV renames can leave two units with the same number

The import planner checks unit numbers for new rows but applies a change to an existing unit's number after checking
only that it is nonempty. A spreadsheet can rename unit A to B when B is already in the same generic, while the normal
editor refuses that change. Validate the complete planned set of final numbers per generic, so a valid exchange of two
numbers can still be applied in one import. [Existing-unit diff](src/gear_tracker/inventory_csv.py:387),
[new-unit validation](src/gear_tracker/inventory_csv.py:567), [normal editor guard](client/src/lib/actions.ts:283)

### 22. Native printing can hide real errors or leave the bridge call pending

The print plugin ignores the Boolean return from the system print-sheet presentation and discards the completion
handler's error. The React page already displays a rejected print promise, but the native side resolves even when the
print job reports an error. A synchronous refusal also has no explicit path to settle the call. Reject failed
presentation and completion errors, while treating ordinary cancellation as dismissal.
[Print plugin](ios/App/App/MainViewController.swift:59), [client bridge](client/src/lib/share.ts:18),
[error UI](client/src/ui/Users.tsx:434)

## P3

### 23. Inventory folds can carry over to an unrelated search

The fold hook compares each query against the query that began the search run. Two different searches that share that
starting prefix can inherit the same manually collapsed sections. The project task list already records this symptom.
Compare against the query active when the fold changed or the preceding query. [Fold state](client/src/ui/folds.ts:27),
[existing task](docs/tasks.md:41)
