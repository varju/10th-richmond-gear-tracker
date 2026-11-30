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

## Late offline edits leave a device out of step

The server replays the full entity history in effective-time order. The client starts from the materialized bootstrap
snapshot and sorts only the events received after that snapshot. A phone can upload an older edit after another device
bootstrapped with a newer edit. The server keeps the newer value while the second device applies the older value on top
and advances its cursor. Recomputing from the same snapshot preserves the discrepancy. An isolated IndexedDB check
reproduced this.

**Considered:** include a way for pull to refresh affected entities when an event precedes their snapshot history, while
preserving the device's optimistic edits.

Code: [Client snapshot and receive](../client/src/lib/store.ts), [client replay](../client/src/lib/replay.ts),
[server entity replay](../src/gear_tracker/derived.py).

## A restored database reuses cursors

A restore preserves `log_id`. Pull detects it only while a device's cursor is ahead of the restored log. If new writes
have already reused that sequence, the server accepts the cursor and skips the replacement events at or below it. The
device can keep records from the abandoned history or miss new ones. In a temporary database, restoring and writing back
to the old cursor gave a successful empty page from pull while the server held a different item name.

**Considered:** rotate the log generation as part of restore, or bind cursors to the event that occupied the sequence.

Code: [Log checks](../src/gear_tracker/sync.py), [restore procedure](../docs/deploy.md).

## Concurrent pool returns create inventory

Both replay implementations credit the full return count to `pool_in`, even when a prior return has exhausted the
holder's balance and there is no missing stock to clear. Two devices can legitimately see the same balance before either
syncs. In a replay check, returning a two-unit checkout twice left four units owned and in. Checkout has a related
accounting error when concurrent checkouts overdraw the same stock. It floors the incoming balance at zero and credits
the full outgoing amount, also increasing owned stock.

**Considered:** preserve the inventory total in replay and surface unresolved quantities when movements exceed the stock
they can account for.

Code: [Python checkout and return](../src/gear_tracker/replay.py), [TypeScript return](../client/src/lib/replay.ts),
[owned count](../client/src/lib/inventory.ts).

## Temporary server failures drop offline work

Push catches any unexpected exception and emits a per-event rejection. The client interprets that as final, removes the
optimistic effect, and stops sending the event. SQLite lock contention can take that path. The same catch covers
failures after the append has committed, so the response can also say that a stored event failed.

**Considered:** use a retryable status for infrastructure failures, preserve idempotency on resend, and separate
committed acceptance from notification and other follow-up work.

Code: [Server push](../src/gear_tracker/sync.py), [client outcome handling](../client/src/lib/store.ts),
[database timeout](../src/gear_tracker/db.py).

## Two devices can bind the same sticker

Push checks whether the code is unbound before the append starts its write transaction. Two concurrent requests can both
read the same unbound state and both commit. Replay picks a binding in effective-time order, leaving one client with a
successful confirmation for a sticker that opens the other item. The same ordering gap affects other state-dependent
checks, including whether someone else has touched a ticket being deleted.

**Considered:** run the check and append under the same write transaction.

Code: [Push ordering, binding rules](../src/gear_tracker/sync.py), [append transaction](../src/gear_tracker/events.py).

## Concurrent server writes lose events

`append_server` allocates a sequence number before opening the append transaction. A second request can allocate and
commit a higher sequence while the first is between those operations, causing append to reject the first as out of
order. Found reports and other server-originated writes use this path. Assistant calls sharing one device ID have the
same gap around batch sequence reservation, and a partially accepted batch can report the whole tool call as failed.

**Considered:** allocate and append under the same transaction, with an explicit atomicity policy for assistant
operations that write several events.

Code: [Server allocation, sequence check](../src/gear_tracker/events.py),
[assistant allocation and push](../src/gear_tracker/assistant.py).

## A counted stack can be deleted while out

The Edit item screen and the delete action both check `status === "out"`. Pools keep status `in` and track holders
separately. An Admin can therefore delete a stack with an outstanding loan and no missing units, removing the item and
return path from the app while the loan remains in history. The assistant already checks the holder counts.

**Considered:** apply the same rule to the UI, client action, and server delete validation.

Code: [Delete control](../client/src/ui/ItemPage.tsx), [delete action](../client/src/lib/actions.ts),
[pool state](../client/src/lib/replay.ts), [assistant guard](../src/gear_tracker/assistant.py).

## Malformed event fields break synced screens

Known fields that readers assume are strings, including item and category names, can enter the log with incompatible
types. Item creation validates a handful of pool and weight fields, category creation has no payload schema, and most
field changes accept arbitrary values. Those records reach every device, where code such as the category sort calls
string methods directly.

CSV export and import share the gap. A non-text name stops the export, other non-text values come back from an unedited
file as changes or errors, a payload `id` key replaces the item's real ID, and a unit number of 0 exports blank.

**Considered:** validate known fields by entity and event type before append while keeping the permission to carry
unknown fields for compatibility.

Code: [Creation validation, field-change validation](../src/gear_tracker/events.py),
[category reader](../client/src/lib/inventory.ts), [CSV export and import](../src/gear_tracker/inventory_csv.py),
[entity fields](../src/gear_tracker/views.py).

## A refused email change keeps the new name

Saving a new name with an email another account uses reports an error, but the name change is already logged and syncs.

**Considered:** make both changes in one transaction.

Code: [`edit_user`](../src/gear_tracker/accounts.py).

## A busy database counts a right password as wrong

Sign-in counts each attempt before checking it. If opening the session then fails on a busy database, the count stays.
On the fifth try the account stays locked.

**Considered:** take the attempt back when `_succeed` fails for any reason but a refusal.

Code: [`sign_in` and `_succeed`](../src/gear_tracker/accounts.py).

## Signing in as someone else retires pending records

The server can revoke a session while it still has unsent work. Sync clears the invalid token and retains the
device-wide queue. Signing in as another user then sends the previous user's records with the new token. The server
correctly refuses the actor mismatch, but the client marks the records permanently rejected.

**Considered:** scope pending uploads to their originating account so the original user can resume sending them after
signing back in.

Code: [Pending queue](../client/src/lib/store.ts), [sign-in](../client/src/ui/SignIn.tsx),
[sync and credential clearing](../client/src/lib/sync.ts), [actor check](../src/gear_tracker/sync.py).

## Joining with the server's device ID leaves a half-made join

A join with the device ID `server` is refused only after the account and password are saved. No "new account" mail is
sent, and a retry says the account exists.

**Considered:** check the device ID before making the account, as sign-in does.

Code: [`join`](../src/gear_tracker/accounts.py).

## A replaced reset link says it was used

After one reset link is redeemed, opening another says it has already been used and to ask an Admin for a new one,
though the new password works.

**Considered:** say the link no longer works and to try signing in first. Changes the client, so it needs a release.

Code: [Refusal](../src/gear_tracker/accounts.py), [Join page](../client/src/ui/Join.tsx).

## A refused photo disappears silently

The client keeps the queued bytes as the only upload copy, but on a permanent HTTP refusal it logs to the console,
deletes the queue entry, and increments the sent counter. The photo then disappears from the waiting count with no
visible failure. This can happen when a picture remains larger than the server limit after local fallback or when a
ticket was removed while the device was offline.

**Considered:** validate size before queuing where possible and keep a visible failed-upload state with an explicit
dismissal.

Code: [Photo queue, upload refusal](../client/src/lib/photos.ts), [waiting indicator](../client/src/ui/Photos.tsx).

## Photo IDs collide on disk

Upload idempotency checks the target entity's current photo list, but all items and tickets write to the same directory
keyed by photo ID and extension. Reuse of an ID on another entity can replace existing bytes or create two files that
the read path cannot distinguish. Reusing an ID after a removal also bypasses the current-list test.

**Considered:** keep a global, durable association between photo ID, owner entity, and content type, and make file
publication safe across retries.

Code: [File lookup and save, per-entity duplicate check](../src/gear_tracker/photos.py).

## A time-zone recurrence aborts calendar refresh

The recurrence parser builds a new `DTSTART` line from the encoded value and drops its `TZID` parameter. It then
compares the resulting naive recurrence against aware bounds. A local weekly event with `COUNT` raised `TypeError` in a
direct parser check, and that exception escapes `refresh_feed` and stops the rest of `refresh_all`. A UTC `UNTIL`
variant fell back to its first occurrence in the same check.

**Considered:** give the recurrence parser the original aware start and isolate errors per feed.

Code: [Recurrence construction, feed error handling, refresh loop](../src/gear_tracker/calendars.py).

## Reservation capacity adds up separate dates

Both conflict implementations add every reservation that intersects the draft, even if those reservations never overlap
each other. With two stoves, a new five-day reservation for one is refused when one existing booking uses a stove on the
first two days and another uses one on the last two.

**Considered:** compare peak simultaneous demand over the draft window and name the bookings contributing to a real
shortage.

Code: [Client conflict calculation](../client/src/lib/reservations.ts),
[server conflict calculation](../src/gear_tracker/conflicts.py), [form save gate](../client/src/ui/ReservationForm.tsx).

## Stock check misses merged stickers

Stock check reads a sticker's raw item ID. Old stickers are intentionally left pointing at a merged record, with normal
Scan following the merge. Stock check can mark that obsolete record as seen or misplaced while still reporting the
inventory survivor as unseen.

**Considered:** resolve the bound ID before looking up, recording, or clearing the sighting.

Code: [Stock-check scan](../client/src/ui/StockCheck.tsx), [normal scan resolution](../client/src/ui/Scan.tsx),
[Unseen list](../client/src/lib/stockcheck.ts).

## Close-together sightings replace each other

Recording a sighting computes the full stock-check value from the in-memory copy and then writes it asynchronously. The
scanner does not wait for an earlier sighting to settle. Two callbacks can read the same list, write different
additions, and leave only the second in IndexedDB.

**Considered:** append a sighting against the current value under an IndexedDB transaction and verify that the check is
still the one that produced the scan.

Code: [Sighting and scanner callback](../client/src/ui/StockCheck.tsx),
[metadata transaction](../client/src/lib/store.ts).

## CSV renames can duplicate unit numbers

The import planner checks unit numbers for new rows but applies a change to an existing unit's number after checking
only that it is nonempty. A spreadsheet can rename unit A to B when B is already in the same generic, while the normal
editor refuses that change.

**Considered:** validate the complete planned set of final numbers per generic, so a valid exchange of two numbers can
still be applied in one import.

Code: [Existing-unit diff, new-unit validation](../src/gear_tracker/inventory_csv.py),
[normal editor guard](../client/src/lib/actions.ts).

## A failed backup write blames the live database

An error writing the snapshot, such as a full backup disk, is reported against the database path.

**Considered:** tell destination errors apart and name the destination.

Code: [`backup`](../src/gear_tracker/backup.py).

## Native printing hides errors

The print plugin ignores the Boolean return from the system print-sheet presentation and discards the completion
handler's error. The React page already displays a rejected print promise, but the native side resolves even when the
print job reports an error. A synchronous refusal also has no explicit path to settle the call.

**Considered:** reject failed presentation and completion errors, while treating ordinary cancellation as dismissal.

Code: [Print plugin](../ios/App/App/MainViewController.swift), [client bridge](../client/src/lib/share.ts),
[error UI](../client/src/ui/Users.tsx).

## Two tabs pulling at once

Tabs on one device share the database, but each holds its own copy of the cursor, snapshot and events. If two pull or
bootstrap at the same time, one can delete rows the other just pulled, fold an old event into the snapshot twice, or
pair a snapshot with the wrong event set. A slower empty response can also rewind the stored cursor; applying one
rewound it from 2 to 0. Web only: the iPhone app has one web view.

**Considered:** note the stored cursor and `log_id` when the request starts; in the write transaction, drop the response
if either changed. Use the persisted event set for snapshot changes. Tried on the dropped `tab-sync` work, where it was
small.

Code: [`receive`, `bootstrap` and `trim`](../client/src/lib/store.ts), [request cursor](../client/src/lib/sync.ts).

## Item edits send and report untouched fields

The **Edit item** form keeps the draft from when editing began and submits every field. `updateItem` compares that draft
with current synced state, so if another device changes the shelf while this person edits only the description, the
older shelf value is sent as a new edit.

Leaving the form with no changes can also ask about unsaved changes once the screen has updated. It compares
`category_ids` and the weight fields by reference, and `categoriesOf` returns a new array each time.

**Considered:** compare the draft by value against its original form values, and submit only the fields the person
changed.

Code: [`EditItem`](../client/src/ui/ItemPage.tsx), [event generation](../client/src/lib/actions.ts).

## Folds stay shut across some searches

A fold shut during one search stays shut in a different search that starts with the same letter. `useFolds` compares
each query with the one that started the run, often a single letter.

**Considered:** compare with the query in force when the fold was set, or with the previous query.

Code: [`useFolds`](../client/src/ui/folds.ts).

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

## Open an item from an unsent record

The rows on **Unsent records** are plain text. Offline, someone checking their queue should be able to tap a record and
get to that item's view.

- Link each row with a known item to `/items/{id}`. The `item` that [`entries`](../client/src/lib/audit.ts) already
  returns covers items, tickets, found reports, codes and gear-list changes.
- A row with no item stays plain text.
- It must work with no network.
- Reword FR-OFF-15, and update the guide if it describes the page. This reaches iPhones, so add it to
  `docs/pending-ios.md`.

Code: [`SettingsUnsent`](../client/src/ui/SettingsUnsent.tsx).

## Keep the last scanned item in reach

On the scanner, the confirmation after a move ("Checked out · Tent 1") goes after 4 seconds and cannot be tapped.

- Keep it up for 8 seconds on the scanner. The item page stays at 4.
- Tapping it opens that item's view. This includes a check-out ticked off a reservation's list. It must work with no
  network.
- The next card opening still clears it.
- Reword FR-OUT-53, and update the guide if it describes the confirmation. This reaches iPhones, so add it to
  `docs/pending-ios.md`.

Code: [`Scan`](../client/src/ui/Scan.tsx), `MOVED_MS` in [`MoveActions`](../client/src/ui/MoveActions.tsx).

## Reload the audit log when back online

Offline, **Audit log** says it needs a connection and stays that way after the signal returns, until a filter changes or
the screen is reopened.

- While the screen is showing that error, load again when the device comes back online, keeping the filters.
- The browser's `online` event can fire before the server is reachable, or not at all if only the server was down. Also
  retry when a sync succeeds.
- A failed **Show more** retries that page and keeps the rows already shown.
- Add a requirement beside FR-USR-24. This reaches iPhones, so add it to `docs/pending-ios.md`.

Code: [`Audit`](../client/src/ui/Audit.tsx).

## One search screen for Home and All items

Searching from Home gives results that differ slightly from **All items**, and has no filters. Both should be the same
search.

- Once there is text in Home's search box, show what **All items** shows: the count, the filters and the list, including
  its rules for opening units.
- Share the component rather than copying it.
- Proposed: render it in place on Home, so the search box keeps focus and the iPhone keyboard stays up. Moving to
  `/items` on the first keystroke risks both.
- Keep the filters in the URL, so back restores them. A filter still set after the text is cleared should keep the list
  up.
- Home with no search stays as it is, and its search box stays first. FR-INV-76 still opens it focused.
- Check whether the desk layout's home screen is affected.
- Add a requirement. Update the Scouter guide's search section. This reaches iPhones, so add it to
  `docs/pending-ios.md`.

Code: [`Home`](../client/src/ui/Home.tsx), [`Inventory`](../client/src/ui/Inventory.tsx),
[`Filters`](../client/src/ui/Filters.tsx).

## Past events offer gear from newer events

A past event's page offers **It's with us** and **Link other gear that is out** for gear that is out under a newer
event. It should not suggest this. Seen when the same gear was checked out again for an upcoming event.

- On a past event, offer neither for gear out under a newer event.
- The **Not returned** filter then hides those lines.
- Cover counted stacks too.
- Reword FR-RES-17, and update the guide if it describes linking. This reaches iPhones, so add it to
  `docs/pending-ios.md`.

**Considered:** treat gear as newer when its check-out is dated after the event's last day. This covers gear out under a
later event or under none.

Code: [`ReservationPage`](../client/src/ui/ReservationPage.tsx), [`outElsewhere`](../client/src/lib/reservations.ts).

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

## Turn unused units into a counted stack

A name saved with labelled units can become a counted stack only once every unit is gone, which takes an Admin deleting
them one by one. Nothing on the page says why **Make this a counted stack…** is missing.

**Considered:** offer it when every unit is untouched (checked in, with no code, history, tickets, notes or photos). The
count defaults to the number of units, the units drop off the lists, and anyone may do it. Otherwise the page says what
blocks it. Needs FR-INV-40 reworded, the `make_pool` tool and the guide.

## Drop the workbox-build glob override

`client/package.json` forces glob 14 on workbox-build to patch a minimatch ReDoS. Remove it once workbox-build depends
on glob 14 or later.
