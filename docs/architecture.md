# Architecture

How Gear Tracker is built, and why. Requirements live in [requirements/](requirements/).

The server is small. The client is where the work is.

## Stack

| Layer    | Choice                 | Why                                                                                 |
| -------- | ---------------------- | ----------------------------------------------------------------------------------- |
| Backend  | Python                 | The maintainer's strongest language. Nothing in the requirements argues against it. |
| Database | SQLite                 | One file. Backups and moving house become a file copy (NFR-DATA-06, NFR-MAINT-05).  |
| API      | FastAPI + Pydantic     | Three endpoints carry the sync. Pydantic models are the only schema.                |
| Client   | TypeScript PWA         | The only way to meet NFR-DEP-01 without an app store. React and Vite, nothing else. |
| Local    | IndexedDB              | Persistence only. Not a query engine; see [In memory](#in-memory).                  |
| Scanning | WebAssembly QR decoder | iOS has no platform API; see [Scanning](#scanning).                                 |
| Labels   | Server-rendered PDF    | Printing needs a computer anyway.                                                   |

Start with SQLite and see how it goes. If concurrent writes ever become a problem the swap to Postgres is contained,
because all writes go through the event log.

## The event log

Everything turns on NFR-DATA-02: movements are append-only, and status is derived. This is the decision the rest of the
design hangs off, so it is worth being precise.

We do not store `item.status = "out"`. We store the events that happened, and compute status by replaying them.

The log is not only about items. Users, locations, codes, reservations, tickets and settings all change offline too, so
they are all events on one log. One replay builds every table the client reads.

```
events
  id            ulid, generated on the device, unique
  entity_type   item | user | location | category | code | reservation | repair | found_report | setting
  entity_id
  type          checked_out | checked_in | note_added | note_corrected | field_changed | ...
  actor_id
  device_id
  device_seq    per-device counter, never reused, gapless
  occurred_at   device clock, raw, when it happened
  clock_offset  the device's estimate of its own clock error at that moment
  effective_at  occurred_at + clock_offset, then clamped; see Ordering
  received_at   server clock, when it arrived
  seq           server counter, assigned on insert; the sync cursor
  payload       json
```

Photos are the exception. They are files, not events, and they never reach a device's offline copy (FR-INV-11).

Three things fall out of this for free:

**Offline merges stop being scary.** Two phones in the same locker with no signal both append events. Neither overwrites
the other. At sync both sets land, and replay produces one ordered history. There is no last-write-wins field to lose a
check-in to (FR-OFF-05).

**History is real, not a side table.** FR-USR-05's audit log is the same log, filtered. There is no separate auditing
path to forget to call.

**Corrections stay honest.** FR-OUT-16 lets a note be edited; the edit is a `note_corrected` event, not a rewrite. The
original stands. The item page renders the current text.

Derived state (current status, holder, home) is a cache. Rebuild it from the log at any time. Never let a write reach it
except through an event. Append-only is not a convention: triggers on the table refuse `UPDATE` and `DELETE`.

Every timestamp is UTC, stored as integer milliseconds since the Unix epoch. Integers sort and subtract without a
parser, and both replays read them the same way. Anything a person reads or picks — a reservation's dates, the 30-day
overdue window — is America/Vancouver, converted at the edge (NFR-DATA-12).

### Ordering

Status is derived by replay, so replay order is part of the data model, not a display choice. Two clients and the server
must reach the same answer from the same events.

`occurred_at` comes from a device clock. Getting from that to a time worth storing takes two steps: correct it, then
bound it.

**Correct it.** Every sync measures the gap between the two clocks. The client sends its time, the server replies with
its own, and the client halves the round trip to estimate the difference. It keeps that estimate and stamps it onto each
event it records afterwards, as `clock_offset`. Sign-in needs a network, so every device has a measurement before its
first offline evening. The device also sends the round trip its last sync took, so the server's own one-way measurement
can allow for the same latency instead of overstating the offset by all of it.

The offset is stored beside the raw reading, never folded into it. If we later learn an estimate was wrong, the events
recorded under it can be recomputed. Destroying the original observation would be the one edit an append-only log cannot
undo.

**Bound it.** The server then clamps `occurred_at + clock_offset` on arrival and stores the result as `effective_at`:

- never later than `received_at` — a device cannot know the future
- never earlier than the `effective_at` of the previous event from the same `device_seq`

The second rule is what stops a check-in replaying before its own check-out. Causality within a device is preserved by
construction; the raw `occurred_at` is kept, but nothing orders on it.

The two steps catch different things, and the clamp alone is not enough. Its window runs from the device's last event to
the moment of arrival, which for a phone that syncs two days later is two days wide. A clock three hours fast passes
through it untouched. Clamping only catches absurd values; the offset catches the likely ones.

What neither catches is a clock that changes between recording and sync — a flat battery, or someone setting it by hand.
The offset measured on Sunday was not the offset that applied on Friday, and a web app has no monotonic clock surviving
a reload to notice the jump. The partial signal is worth taking: when a fresh measurement differs sharply from the
stored one, the events recorded under the old estimate are suspect, and are flagged rather than trusted. "Sharply" is
more than a minute. The fresh measurement itself allows for latency, using the round trip the device last reported, so a
slow push on poor signal is not mistaken for a moved clock. The flag is a row in the `flags` table, a work queue for a
person; the event itself is stored as it arrived.

**Replay order is `(effective_at, device_id, device_seq)`.** Every field is server-assigned or device-monotonic, so the
order is total, stable, and identical everywhere. "Current" — an item's status, its holder, the text of a corrected note
(FR-OUT-16) — means the last event in that order.

Across devices, corrected time is still only a guess at what really happened first, and better clocks do not change
that. Two people scanning the same tent seconds apart cannot be separated by any clock we could build. Where the guess
could be wrong in a way that matters — two check-outs of one item from different devices with no check-in between
(FR-OFF-10) — replay picks an answer and flags the pair for the Quartermaster. It does not silently pick and move on.
The pair lands in the item's derived state as a `conflicts` entry, so it is part of replay, covered by the shared
vectors, and shipped to every device with the snapshot.

So the offset is not what makes ordering correct; `device_seq` and the clamp do that. It is what stops the history
reading wrong. A movement logged at 14:20 that happened at 11:20 is the kind of error a Quartermaster notices, and it
costs more trust than it looks like it should.

## Sync

Three endpoints. No framework.

```
GET  /sync/bootstrap                            -> { snapshot: {...}, cursor, log_id, server_time }
POST /sync/push   { device_id, client_time, events: [...] }
                                                -> { accepted: [ids], rejected: [{id, reason}], log_id, server_time }
GET  /sync/pull?since=<cursor>&log=<log_id>&snapshot=<cursor>
                                                -> { events: [...], cursor, log_id, server_time }
```

Every response carries `server_time`, so each sync re-measures the clock offset described in [Ordering](#ordering).

**Bootstrap** is how a device gets a working copy. Replaying 90 days of log cannot produce one: a tent last touched two
years ago would simply not exist on the new phone. So the server derives current state itself and ships it — items,
users, locations, unassigned codes, open reservations, open tickets, settings — with the cursor it was true at. History
older than the retention window is never on the device; the state it produced is (FR-OFF-14).

The same asymmetry applies to trimming. A device drops history past 90 days, and derives nothing from what it dropped.
It never drops an event it has not yet pushed (NFR-DATA-03).

**Push** is idempotent on event `id`, so a retry after a dropped connection is safe. An id already stored counts as a
resend only from the device that stored it; from any other device it is refused. The actor is not compared, since a
device's unsent work goes up under whoever signs in next. Events are batched into one request, never one call per event
(NFR-PERF-05). A day's work is about 100 events and roughly 30 KB, so the 5-second target (NFR-PERF-04) is spent on
round trips, not payload. Anything the server refuses comes back in `rejected` with a reason; the device keeps it and
shows it rather than dropping it (NFR-DATA-01). Each event's rules are checked inside the write transaction that stores
it, so two pushes binding one sticker cannot both pass. A database that cannot take the write in time (a lock held past
the busy timeout, a full disk) fails the whole push with HTTP 503 `unavailable`. That is not a refusal: the device keeps
everything unsent and retries with back-off, and events stored before the failure are matched by id. The drift flag and
the close of a deleted ticket are written in the same transaction as the event, so another writer cannot leave them
undone. A lock or disk failure there, or one that ends the transaction, is a 503 like any other; any other failure there
is logged and the event stands. After a device push commits, the email is read and sent once, and a failure is only
logged: a resend of a stored event is skipped, so nothing after the commit runs again.

**Pull** is a cursor over `seq`, a server counter assigned inside the insert transaction. It is not a cursor over
`received_at`: two events can share a timestamp, and an event can commit after a later one has already been read, so a
time cursor skips work silently. `seq` cannot. Pull returns `seq > cursor`, ordered by `seq`.

A cursor the server can no longer honour — older than retention, or from a database that was restored — gets an answer
that says so (HTTP 410, `re-bootstrap`), and the device bootstraps again. A cursor alone cannot tell a replaced database
from the same one, so the log carries a random `log_id`, set when the database is created and replaced after a restore,
because a restored log hands out again sequence numbers devices already hold. The device sends the id its snapshot came
from, and a cursor from a different log gets the same 410.

An event can also land behind what a device already has: a phone that syncs on Sunday delivers Friday's edit to a tent
another phone changed on Saturday. A device replays the events it holds in order, so if it holds Saturday's change as an
event, it puts Friday's beneath it. If Saturday's change is inside its snapshot, it cannot. So the device sends
`snapshot`, the cursor its snapshot holds everything up to. A page with an event that sorts before one of its entity's
events at or below that cursor gets a 410 with `late-event`. The device bootstraps again and keeps its history. That
costs it one full snapshot download, which FR-OFF-11 would rather avoid, and its offline timeline lacks the late event,
which arrived inside the new snapshot. An older build sends no `snapshot` and gets no such 410; it stays out of step on
that entity until its next bootstrap. An older web build in another tab can trim folded events into its stored snapshot
a second time, so that browser's counts stay wrong until its next bootstrap; the iPhone app has one web view, so this is
web only, and accepted. Until its next bootstrap a device that upgraded sends its cursor as `snapshot`, so it may
download one full snapshot it did not need. A folded event the server has not sequenced keeps the device's own time.
After a trim, `snapshot_cursor` can sit above some held events, which can cost an extra snapshot download. It must never
be lowered, because a lower value would hide a late edit behind a folded event.

Who is calling is settled before any of this runs. The app takes an `authenticate` callable and hands each route a
`Principal`: user, device, and whether the account is still active. M4 supplies the real one.

Sync runs on app open, on regaining connectivity, when the app comes back to the front, and the moment anything is
unsent (FR-OFF-03). It also runs every 30 seconds while the app is on screen, so a check-out on one phone reaches
another within half a minute. A record reaches the server within a second of being made; records pile up on the device
only when a sync fails, and then a watcher retries with a growing delay until one succeeds or the network returns. Sync
never blocks the screen (NFR-PERF-06).

Polling every 30 seconds, rather than holding a socket open, is a deliberate choice. A WebSocket or server-sent events
would need a connection held open through the group's proxy and tunnel, a reconnect path on every phone, and a second
delivery path to keep honest beside pull. Half a minute is fast enough for two phones in one locker, and it costs one
request the server already answers.

**A deactivated account's device can still push queued gear movements** until its session is revoked (FR-OFF-06). The
first push that lands triggers that revocation. The records are kept because they are true regardless of who has since
left the group; rejecting them instead would violate NFR-DATA-01.

An Admin can also revoke one device without touching the account, for a phone that was lost (FR-USR-14).

**Each session row remembers its device** (NFR-DEP-16). Every request sends `X-Gear-Client`: `web <commit>`, or
`ios <version> (<build>) <commit>` from the app. The row keeps that version, when it was last seen, and a short label
such as "Safari on iPhone", made from the User-Agent and the header (`clients.py`); never the raw User-Agent.
Authenticating is a read, so the row is rewritten only when the version changes or last seen is a day old: a write per
request would queue every sync behind SQLite's one write lock. The label is refreshed on the same write, so a session
from before this gets one on its next request. Older app builds send no header and show version unknown. The devices
list shows each device's most recently seen row, and `client_versions` counts devices per version, so an old API shape
is dropped only once no device sends it.

### Why not a sync framework

The append-only log makes sync small enough to own. A framework would be the largest and least familiar dependency in
the project, which is the opposite of what NFR-MAINT-02 asks for. Roughly a few hundred lines, readable by whoever
inherits this.

The cost is that replay exists twice: once in Python on the server, once in TypeScript on the client. They must agree or
the client shows something the server does not believe. Keep the ordering rules in one place — a set of JSON test
vectors under `vectors/replay/`, each a list of events and the state they must produce — and run them from both test
suites (NFR-MAINT-04).

## History

A device holds 90 days of events, which is right for a locker and wrong for "when did we buy this tent". So the history
screens ask the server first, and fall back to what the device holds (FR-INV-31).

```
GET  /history/<entity_type>/<entity_id>         -> { events: [...], server_time }
GET  /history/<entity_type>                     -> { events: [...], server_time }
```

Signed-in callers only. Events come back in replay order, shaped exactly as pull sends them, so the same code draws
both. The screen adds anything this device has recorded and not yet pushed, matched by event id, because a note written
a minute ago must not vanish when the signal returns. Nothing is cached: this is a read, and a stale answer would be
worse than a slow one.

A merged duplicate is its own entity, so an item page asks once per id it follows (FR-INV-13). The repair report asks
for the whole `repair` type at once, because it is a list of tickets rather than one. On failure or with the device
offline the screen says "Offline: what this device knows, the last 90 days."; on success it says nothing, because there
is nothing missing.

### The audit screen

The audit log is the same log again, narrowed rather than sliced (FR-USR-24).

```
GET  /audit?type=&actor=&entity_type=&from=&to=&item=&offset=   -> { events: [...], more, server_time }
```

Admins only, and there is no fallback: a device holds 90 days, so an offline answer would be a partial one presented as
whole. The screen says it needs a connection instead.

`from` and `to` are calendar days where the group is (NFR-DATA-12), both inclusive. `localtime.day_span` turns them into
the millisecond bounds the log is stored in, and is the one place that knows the zone. Rows come newest first, which is
replay order reversed, so the `events_replay` index serves them without a sort. A page is 100 rows; `more` says whether
another follows, and the screen asks again with `offset`.

`item` narrows to one item and what hangs off it (FR-USR-37). `derived.item_scope` finds its merged duplicates and
tickets in the cache, matches gear lists in SQL, and walks the item's codes' logs. A code release names no item, so the
code's earlier bind says which.

## Client

### In memory

500 items is small. Load them all at start, hold them in memory, and filter in JavaScript. NFR-PERF-01's 200 ms search
budget is then met by an array filter with room to spare, and there is no client-side query language to learn or debug.

IndexedDB is the persistence layer underneath: write through on change, read on boot and when a tab comes back to the
front, to pick up another tab's writes. NFR-PERF-07 budgets 10 MB for 500 items, which is generous for records with no
photos.

### On the device

Two stores: `meta` (device id, session, cursor, clock offset, snapshot) and `events`. State is the snapshot with every
known event replayed on top, recomputed on each change; at this size that is cheaper than keeping it incrementally
correct. Every event this device records is stamped with the current clock offset (NFR-DATA-13) and marked unsent until
the server confirms it. An event the server rejects is kept for the record and no longer replayed.

Each sync pushes first, then pulls until a page comes back empty. The server records each pushed event as the signed-in
user's, so what one person left unsent goes up under whoever signs in on the device next. On a 410 it bootstraps again;
unsent work survives a bootstrap and is replayed on top of the new snapshot. After a `late-event` 410 its sent events
stay too, marked as inside the snapshot: history for the timeline, the waiting check-outs (FR-OUT-05) and the name
suggestions, never replayed. Any other 410 drops them, since a restored or replaced database may not hold them. After a
sync, events older than 90 days that the server has already sequenced are folded into the snapshot (NFR-DATA-03).
Nothing unsent is ever folded. Tabs share the stores, but each holds its own copy in memory. A pull page or snapshot is
dropped if the stored cursor, log or snapshot moved after its request went out, because another tab synced meanwhile;
the tab re-reads the stores and goes on at its next sync. Bootstrap and trim work on the stored events, not the tab's
copy.

Leaving a screen that holds a draft asks first: save, discard, or keep editing (FR-INV-20). Each form registers its
draft through one hook, and every exit goes through one guard that either runs at once or waits for the answer. The
browser's own question covers closing or reloading the tab.

Back follows the way in, not a fixed path: every entry the app pushes records how deep it is (`lib/router.ts`), so the
back arrow calls the browser's own back, and falls back to a named path only when the screen was opened cold, such as
from a sticker's URL. The lists hold their search, filters and sort in the query string and replace the entry as they
change, so a step back restores the view someone left and typing does not fill the back button with keystrokes.

The phone's home screen holds only what someone at a locker came to do: scan, search, and add an item, with alerts above
them and every other screen in a "More" fold. Scan has no mode: the card picks the move from the item's state, and
offers no default when someone else holds it (FR-OUT-06). The full list lives at `/items` instead, because 500 rows
pushed Scan off the screen and the list is the least of what a locker visit needs (NFR-USE-01, NFR-USE-03). A search on
Home renders the same `Search` as `/items` in place, so the box keeps focus and the keyboard stays up.

The Python server serves the built client, so one process is the whole deployment. In development Vite serves the client
and forwards API calls.

### Wide layout

One breakpoint at 900 px (`lib/wide.ts`, repeated in `styles.css`). Above it the same app is arranged for a table
(NFR-USE-10): the sections leave the phone's More fold for a sidebar that stays beside every screen, the home screen
opens on exceptions and then what is out, and the inventory becomes a sortable table with search and filters always in
view. Below it nothing changes; the phone layout is not adjusted to suit the desk.

Most of the difference is CSS. `useWide()` is for the few screens whose element order must differ, because a grid cannot
reorder what the DOM does not allow: the reservation form and the reservation page. The item page splits into two
columns with wrapper elements alone, since its order already suits both. The desk home and the inventory table are
separate components, chosen by the router, because they answer different questions from the same state.

Tap targets keep their 44 px at every width. The same components are opened on a phone, and a mouse is happy with a big
target (NFR-USE-03).

### Photos

Photos are server-only and never cached (FR-INV-11). They are fetched on demand when online. This is what keeps the
offline copy small and the sync target honest — one phone photo outweighs a day of events by two orders of magnitude.

They are plain files in `photos/` beside `gear.db`, on the same volume, named by a ULID the device made. No object
store, no second service. Whatever snapshots and copies the database already covers them, and moving house stays a copy
of one directory (NFR-MAINT-05). `gear-serve --photos` moves the directory for anyone who needs it elsewhere.

The bytes and the record are kept apart. A device shrinks the picture (1600 px, JPEG) and, with no signal, holds it in
its own IndexedDB store, outside the event log and outside the snapshot. At the next sync, after push and before pull,
it `PUT`s the bytes under that id. The server writes the file, then appends `photo_added` itself, with the uploader as
actor; a device may not push that event, because a record of a file the server does not have is a broken link. The event
comes back through pull like any other, so every phone knows the photo exists and can fetch it when online. The id being
the device's makes a retry after a dropped connection idempotent: the server sees the upload already on the log and
writes nothing. A refusal a retry cannot fix (a 400, 404, 413 or 415) stops that photo going up but keeps its bytes: it
is listed with the records the server refused, with the server's reason, until the person discards it. The id names the
file, so one used on any other record is refused, even after the photo is removed. Removing a photo is `photo_removed`
from the device. The file stays on disk. The log is append-only, the event says the photo is no longer shown, and a
volunteer who wants the disk back can compare the directory with the log.

`<img src>` cannot carry the bearer token, so the app fetches the bytes and shows them from memory. The service worker
never answers a `/photos` request, and the server sends `Cache-Control: no-store`.

### Service worker

Caches the app shell so it starts offline within 3 seconds (NFR-PERF-03). It does **not** do background sync: iOS does
not support it, so the app opening is the reliable trigger (FR-OFF-03). Use Background Sync on Android as a bonus, never
as a design assumption (FR-OFF-08).

A new build waits until the person taps **Reload** (NFR-DEP-14). The app looks for one hourly and when the tab returns.

Because nothing can sync a closed app on iOS, the unsent count is a persistent banner on every screen (FR-OFF-04), and
work pending more than 3 days interrupts on open (FR-OFF-09). Visibility is the mitigation. The banner gives a fresh
record a few seconds to land before calling it unsent, so a save does not flash yellow on every tap.

### Keeping the data alive

iOS deletes a website's storage after 7 days without a visit. A phone that scans gear on Friday and is not opened again
would lose the evening's work, which is exactly the failure NFR-DATA-01 forbids. Two defences, both required:

- **Install to the home screen** (NFR-DEP-06). Home-screen apps are exempt from the 7-day rule. This is why that
  requirement is a Must and not a nicety. Install before recording anything: on iOS the installed app has its own
  cookies, local storage and IndexedDB, so it opens signed out and empty and cannot rescue what is already sitting in
  the Safari tab. The prompt says so, and only iOS sees it. On an iPhone or iPad, in any browser, it points to the
  group's App Store app instead, when the group setting holds that app's link (`iphone_app_url`, NFR-DEP-12). An iPhone
  or iPad already running it from the home screen is offered the app too, for its scanner (see
  [Native scanner](#native-scanner)), not its storage. A web page cannot tell whether the app is installed, and Safari's
  own app banner did not show for this unlisted app, so the prompt is one line linking to the App Store page, which says
  Open when the app is already there. Only the signed-in shell shows either, so a finder never does (NFR-DEP-13).
  Android has no time-based clearing, and its installed app shares the browser's storage, so an Android phone is never
  asked; installing there is a shortcut, not a defence. The icon is named for the group: the server rewrites `name` and
  `short_name` in the built manifest from the group setting, because a build cannot know whose gear it is.
- **Ask for persistent storage** via `navigator.storage.persist()` (NFR-DATA-11). Chromium grants it to a site that is
  installed, bookmarked, or used often; otherwise it keeps the data until the phone runs low on space, then clears the
  least recently used sites first. iOS refuses every site. A refusal is not shown: the unsent count is already on every
  screen, and the answer to both is the same, open the app with signal.

Neither promise covers a full disk. A browser may still clear the site to free space, and Apple publishes no rule for
when. Sync on every change, on open, and on regaining signal keeps that window to minutes with signal and hours without.
A lost record is a missing movement, not a broken database; the next scan of the item puts it right.

### Store wrapper

A Could (NFR-DEP-11). Built in `ios/`, and released as an unlisted App Store app.

**What it buys.**

- Storage Apple does not purge. The home-screen install is the one step a volunteer can skip, and skipping it puts their
  Friday's work under the 7-day rule. An app from the App Store keeps its own storage, so the install step and the
  prompt around it go away.
- Offline from the first launch. The client is on disk from install, not in a cache that may be missing or stale.
- Links that open the app. Join links and sticker URLs can open it directly. A home-screen web app on iOS cannot do
  this; links always open Safari.

Print and password AutoFill are not gains: Safari already has them, and the wrapper only matches it. The scanner is
native ([Native scanner](#native-scanner)), and background sync is still not on offer.

**What it is.** Capacitor around the built client, the bundle shipped inside the app and served from a local scheme, so
the shell is on disk and offline needs no service worker. The same code talks to the same server. No feature lives only
in the wrapper; a volunteer on the web must never be second class, or NFR-DEP-01 is dead in all but name.

**How it differs from the web build.** One build flag, `SERVER_URL`, makes the native build; no Capacitor code ships to
the browser. The page's origin is `capacitor://localhost`, so:

- API calls go to `SERVER_URL`, and the server lets that one origin in by CORS, with the bearer and version headers.
  Photos already come through `fetch` with the headers, so they need nothing more. A header the server does not allow
  fails the preflight, and so every request: deploy the server before an app build sends a new one.
- Links people copy, print or mail (join links, the MCP address) are built from `SERVER_URL`, not the page's origin.
- No service worker, no manifest, no install prompt.
- WKWebView cannot download, open a window, or print. A file goes to the share sheet instead (`lib/share.ts`), and print
  goes through a small plugin in `MainViewController.swift`.
- A swipe from the left edge goes back (NFR-USE-13). It fires `popstate` after the screen has changed, so it cannot ask
  about a draft; `lib/swipe.ts` turns it off while `unsaved.any`.

Join links and sticker URLs open in the app once the site names it (universal links; see
[deploy.md](deploy.md#linking-the-app-to-your-site)). iOS hands the link to `MainViewController.swift`, which holds it
until the page asks; `lib/links.ts` takes off the `SERVER_URL` prefix and goes to that route. A link that launches the
app waits for the page to load. Without the site's half, the links open in Safari, and the person signs in to the app
afterwards.

**How it ships.** Unlisted App Store distribution: a request form, approved before App Review, then a normal App Review.
Review rejects the app while the request is pending. The app is hidden from search and charts and installs from a link.
The switch to unlisted is permanent for that app record. Every client release then passes review, a day or two of
latency, and a phone can lag a release behind, so the server keeps sync compatible with the previous store build.

**What can kill it.** Guideline 4.2, minimum functionality: Apple rejects apps that repackage a website. A bundled
offline client with camera access is more than that, but the call is Apple's, and the first submission is the test.
Android is untouched: the web client stays the only route there.

**Gate.** Waived. It was to wait for first feedback (M10) to show volunteers failing to install, or losing work to the
7-day rule.

## Inventory

Items and locations are entities on the same log as everything else: `created` once, then one `field_changed` per edit,
with the old value kept. Retiring an item is a field, `retired`, so the item and its history stay (FR-INV-04). Deleting
one is another field, `deleted`, written by an Admin for a record made in error (FR-INV-32): it hides the item
everywhere, including from "show retired", and the app offers no way back. An event that lists it leaves it out when
read (FR-RES-64). The log and the photo files stay. Its codes are released in the same push (FR-TAG-14), so the stickers
are free for the item that is real, and the server refuses to bind a code to a deleted item after that. It also refuses
a delete while any of the item is out or missing, or a generic still has units (FR-INV-32, FR-INV-84), which an older
app build allows. When the server refuses a delete from a device whose state is out of date, the item can still lose its
stickers; scanning a sticker puts it back.

**Weighed gear.** An item with an `empty_weight` and a `capacity` (each `{value, unit}`, lb or kg; a unit's capacity
falls back to its generic's) is weighed to see what is left, such as a propane tank (FR-INV-62). A reading is the
`weighed` event, `{value, unit}` as typed, or `{value: null}` for Unknown; `refilled` is a full reading. Replay keeps
the latest as `reading`, and the amount left is worked out when shown, in the item's unit. A build that predates the two
event types skips them like any unknown type (`KNOWN_EVENT_TYPES`), and shows a change to either weight field in History
as a raw value until updated. Such a build also checks weighed gear in without a reading, so replay marks a reading
`stale` when the item goes out after it, and the amount left is not shown until the next weighing (FR-INV-69).

**Generic items and units are both items.** A generic has `generic: true` and no code; a unit has `parent_id` and a
`number` unique under that parent, and no name unless a nickname is set. Display name is derived: the parent's name, the
number, the nickname if any. One entity kind means one form, one page, one search, and photos and description work the
same on both. The guards are two checks: a generic takes no code and no movement. There is no type entity; a type was a
name with nothing behind it, and a generic is where that name lives now (FR-INV-21).

Making a single item generic creates a new generic and sets `parent_id` on the old item (FR-INV-26). Nothing about the
old item's history is rewritten. Numbers are picked on the device and can collide when two phones label the same generic
offline; the second to land keeps its number and the unit page says so, the same trade as every other offline race.

Three things the app names differently from the data. The item field the requirements call notes is `description`,
because `notes` in derived state is the list of per-movement notes (FR-OUT-13). The label the app calls a shelf is
`sub_location`, named before the yard's trailers made "shelf" the word people used anyway (FR-SET-03). And `added_at`
and `modified_at` are written by replay from the event's effective time, not sent by the device, so a phone with a wrong
clock cannot set them (FR-INV-03). Only `created` and `field_changed` move `modified_at`; movements and notes do not.

Locations are deleted by setting `deleted`; the row stays so items still pointing at it keep a name. The in-use check
(FR-SET-05) runs on the device against its own state, which is the only state it has. Two phones offline at once can
race it: one deletes a location while the other files an item there. The item wins, the location is hidden, and the
item's home still reads correctly. That is rare enough to accept and cheap to fix by hand.

An item's home can instead be a person: `home_user_id`, set by `field_changed` and never alongside `home_location_id`
(setting one clears the other, and a person home clears the shelf). Replay treats it as any other field. An older app
build does not know it and shows no home; the gear is still in and moves as usual. A person made inactive keeps what
they keep, and the item reads "Kept by Sam (inactive)".

**Categories** are entities like locations (FR-SET-07): the same create, rename and delete. Unlike a location, one in
use can be deleted (FR-SET-12): no item event is written, because readers drop deleted category ids. Each item carries
`category_ids`, a list, on a single item or on a generic; a unit carries none and reads its generic's, so re-filing a
generic re-files its units. An item from before September 2026 may still carry the old, single `category_id`, and
readers treat it as a list of one. A change records the categories added and removed (`added`, `removed` on the
`field_changed`), and replay applies only those, so two phones changing one item's categories offline both land; `value`
still carries the whole list for older app builds. An older build replays the event by its `value`, so after concurrent
offline edits it shows the last sender's list until it gets a fresh copy, and an older build that edits categories after
a concurrent change still sends a whole list built from its stale view; the fix holds fully once old builds are gone.
The phone list groups by category, uncategorised last; the desk table gets a sortable column instead, because a table
already sorts.

**CSV export and import** (FR-RPT-03, FR-SET-11) are one module, `inventory_csv.py`, reached from Settings and from
`gear-admin export` and `gear-admin import`. The export is derived state, one row per live item, home and category by
name so a spreadsheet reads it; code, status and holder are there to read and are ignored on import. The import is the
same columns back: a row with an id is an edit, a row without one an add, each written as ordinary events by the server
as the Admin. The whole file is checked before anything is written, so one bad row stops it and the errors name their
rows.

Shelves are labels on items, not entities (FR-SET-03). The suggestion list is whatever labels are in use.

### Codes on the device

A code is an entity whose id is the code itself. The server creates them when it prints a sheet; devices may only bind
them, with one `code_bound` event carrying the item id. Replay records `item_id` and `bound_at` on the code and nothing
on the item, so an item's codes are found by reading the codes. Every one resolves to the item (FR-TAG-05, FR-TAG-20);
the one bound last is its current code, which the CSV export and the assistant show. The server refuses a second binding
of the same code at push time; the two-phones-offline race leaves the loser's item without a code and a rejection
explaining why.

A device may also release a bound code, deliberately, with a `code_released` event that clears `item_id` (FR-TAG-14).
Unlike a replace, this is not superseded by a new sticker: the code goes back to unassigned and may be bound to a
different item later. The server refuses to release a code that is not on anything. A bind or release that sorts before
another bind or release of the same code is refused too: the code's state it was checked against is not the one replay
applies it to.

A pool (FR-INV-34) may carry a code too, on the container that holds the stack rather than on a labelled unit
(FR-TAG-15): the same `code_bound` event, targeting the pool's own item id. The guard that refuses a code on a generic
checks for units, not for `generic` alone, so a pool clears it while a plain generic still cannot take one (FR-INV-21).
Scanning a pool's code offers a count field instead of the one-tap card, since a pool moves by count, not by holder
(FR-OUT-25).

Scanning lands on `/g/<code>`, the same path a sticker's URL has, so a camera app and the in-app scanner take one route.
Assigned or replaced: open the item. Unassigned: create or bind. Unknown: say so, and suggest a sync, because a freshly
printed sheet is unknown to a phone that has not pulled since.

## Merging duplicates

The same tent entered twice is fixed with one `field_changed` on the duplicate: `merged_into`, naming the survivor
(FR-INV-13). Nothing is rewritten. An append-only per-item log cannot move history from one id to another without
forging events, so the pointer stays and readers follow it.

What follows the pointer: a sticker on the duplicate opens the survivor; the survivor's history and repair tickets
include the duplicate's; a reservation that named the duplicate packs the survivor; the list hides the duplicate; and
the server refuses to check the duplicate out. What does not: notes stay on the duplicate's page, which is still
reachable and says where it went. Only an Admin merges two records, and only an item that is in. A fold that changes one
record's kind writes the same pointer and is open to anyone: a single item into a new pool (FR-INV-34), a generic with
nothing left under it into a single item (FR-INV-33, FR-INV-39), or a generic and its unused units into a pool
(FR-INV-40). Unmerging is another `field_changed`, setting `merged_into` back to null, offered on both pages: the
survivor lists what was merged into it, one line each, with the way back beside it.

A generic becomes a pool by folding each unit into it, then the generic, so an older build reads it as merges it already
knows. The device decides which units are unused, from its own state. The server refuses to fold an item that is out
into a pool, and a generic that still has units, so a unit checked out on another phone meanwhile stays out under its
generic; the pool keeps the full count until someone recounts it. A check-out that lands after the fold is refused like
any check-out of a merged item.

**Merging is not grouping.** A merge says two records are one thing, and one of them has to go. Grouping says two things
are the same kind, and both stay (FR-INV-30). So grouping writes no `merged_into`: it makes a generic and sets
`parent_id` and a number on each item, the same three fields FR-INV-26 writes, and nothing is hidden or followed
afterwards. Picking a generic, or one of its units, joins the generic already there rather than making another. The tell
is whether the gear exists twice in the locker. Two tents means a group; one tent entered twice means a merge. Grouping
is an ordinary edit, so anyone signed in may do it; merging stays with an Admin, because it takes a record off the list.

## Movement

A check-out is `checked_out` with the holder, the session's event name, and nothing else; a check-in is `checked_in`.
The holder is whoever is signed in, except on a transfer to another member (FR-OUT-26), where it names them and the
actor is still the person who tapped. Gear handed to someone without an account is covered by Send home with
(FR-OUT-46), not a holder field that would need its own list of people.

Gear sent home with someone (FR-OUT-46) is a `cleaning_started {cleaner, movement_id}` with no count, on a single item
that is out. `movement_id` names the check-out it goes home from, so a send-home that arrives after the gear came back
and went out again is ignored. The check-out stands: its holder, event, reservation, `since` and any open double
check-out are untouched, and replay adds `cleaner` and `cleaning_id`, the event's id, to the item's movement. An earlier
build wrote this as a superseding `checked_out` with a `cleaner`, and replay still reads that. A transfer of gear at a
cleaner's home is a superseding `checked_out` with no `cleaner`: replay carries the cleaner and `cleaning_id` across, so
a transfer made without seeing the send-home keeps it too. There is no list of cleaners: the suggestions (FR-OUT-48) are
the distinct names on this device's `cleaning_started` events, and on the `checked_out` events of earlier builds, as
`cleaner_corrected` now reads them, so every Scouter's names arrive with sync and age out with the 90-day window.
`cleaner_corrected {movement_id, cleaner}` renames a send-home, appended as `event_corrected` is (FR-OUT-50). It matches
a lot or movement that still has a cleaner and whose `cleaning_id`, else its `id`, is `movement_id`; gear that has come
back is left alone. `cleaning_started {cleaner, count, holder_id?}` sends part of a pool that is out home: that holder's
lots not yet at a family take the name, oldest first, splitting a lot when only part goes. Counts, holders and events do
not change. `cleaning_ended {cleaner?, count?, holder_id?}` is gear sent home back with its Scouter (FR-OUT-51): a
single item's movement loses its `cleaner` and `cleaning_id`; a pool's `count` of that holder's lots under `cleaner`
lose theirs, splitting a lot when only part comes back. Counts and holders do not change.

A pool's lot carries the `cleaner` and the `cleaning_id` of the `cleaning_started` that sent it home. Lot ids stay
unique: a lot sent home whole keeps its id, a part of one takes the event's id, and one send-home can span several lots.
A `checked_in` may name one, and replay then takes the count from that cleaner's lots first, oldest first. What is left,
and any return that names nobody, comes off the part no lot explains, then the ordinary lots, then the cleaning lots
(`return_lots` and `returnLots`, FR-OUT-47). `pool_in` and `pool_out` never depend on the choice, so a build that
ignores `cleaner` shows the right totals and differs only in which lot a count is filed under. Both fields are optional,
so older builds keep syncing.

A return that picks no holder (FR-OUT-59) is split on the device, or by the assistant, into one `checked_in` per holder
(`returnFrom` in `inventory.ts`, `return_from` in `views.py`). The returner's events are the reservations of gear they
have out, and of gear they checked in earlier that day, read from the log: the device's own events, or the server's.
Replay and older builds see only ordinary returns. Within each holder, replay still decides which lots go, so a count
matched to an event may clear that holder's older lot instead.

A stack that comes back short records the loss with `pool_missing {count, holder_id?, cleaner?}` (FR-INV-46). Replay
takes the count, clamped to what the holder has out, off that holder as a return does, files the lots the same way, and
adds it to `pool_missing` instead of `pool_in`. Clamping keeps two devices marking the same one safe.
`pool_found {count}` (FR-INV-47) moves up to that many from `pool_missing` back into `pool_in`. Owned is in, out and
missing together. `pool_written_off {count, reason?}` (FR-INV-49) drops up to that many from `pool_missing` for good, so
owned falls. The field is absent until the first mark, so existing vectors do not change, and an older build skips
`pool_missing`, `pool_found` and `pool_written_off`. Until it updates, it shows a missing count as still out to the
holder.

A return credits `pool_in` with what the holder had out; any more was returned already by another device, or marked
missing, and is dropped. Only a found or written-off count changes `pool_missing`, so a repeated return cannot clear a
count marked missing from someone else. When a holder returns a stack on one phone while another marks part of it
missing, the count stays missing until someone taps Found. Builds released before this change still clear it, so after
such a race they show that count as in until they update. Check-outs merged from two devices can take more than are in:
`pool_in` goes below zero instead of stopping there, so owned holds (FR-INV-83). An older build still floors `pool_in`
and credits a whole return, so after such a race it shows owned too high until a recount or its next update. A return
that sorts before its own check-out, from a clock set wrong, finds nothing out and credits nothing; owned stays right,
but the holder's count needs correcting.

The session event (FR-OUT-05) is a device setting in `meta`, for plain scanning. A check-out made with no session
running, or before its event is answered, moves at once with no event and no reservation. Its movement id joins
`session_waiting`, which starts the session. A strip then asks the event: the bar above the viewfinder on the scan
screen, above the actions on an item page. It ignores taps for half a second after it appears, so the tap after a
check-out is not taken as an answer. A transfer made before the answer keeps the event and reservation the gear is out
under (FR-OUT-56), so nothing drops off an event's list, and its id waits in place of the one it supersedes. A pool's
send-home or return from home that splits a waiting lot gives the moving part the new event's id; that id waits too. The
answer, from the strip or from **Change** on **Events**, finds or makes the reservation as a check-out would (FR-OUT-45,
FR-RES-38). It appends an `event_corrected` for each waiting move by id, joins the gear to that list, and only then
takes the id off `session_waiting`. A retry skips a move that already reads as the answer, so nothing is corrected
twice. The last write saves the answer and drops the ids it answered; a check-out that joined the list meanwhile is
answered in another pass. The strip shows until that write lands. A return of a waiting move, or a correction of one by
hand, takes it off the list; the last one off ends the session, keeping its event as Last used. A check-out from a tab
that missed the answer takes the answer at once instead of reopening the question. There is no Cancel: the moves are
done, and ignoring the strip loses only the event. `session_waiting_user` names who made the waiting moves. Signing out
leaves the list, so an expired token loses nothing. To anyone else signed in, that session has ended: they see no strip,
and their first check-out starts a session of their own.

`session_event_at` records when the session last started, was set or answered. A move moves it on in the same write, if
the `meta` read in that transaction says the session still runs: for a check-out or transfer, under the event the move
stamped; a return, which stamps no event, moves on whatever session runs. Packing moves and a recount do not. A session
ends four hours after that (FR-OUT-38), and the waiting list lapses with it (FR-OUT-57). The check is made when the move
is made, not when the screen drew, so an event that ended since waits for a new answer rather than recording nothing. It
is not a record, so two phones at one camp each type the name once and nothing is shared or reconciled. The server sees
only ordinary check-outs and corrections.

Changing the event mid-session leaves earlier moves under the event they were made with; the item page corrects one
(FR-OUT-41).

Packing a reservation neither uses nor moves on the device's session (FR-RES-25). A check-out or Take over on its scan
screen, card or list row, takes the event and `reservation_id` from the reservation itself (FR-RES-03), so a long
evening of packing never lapses (FR-RES-24) and a plain scan afterwards never counts toward it. A return records
neither, and a transfer to someone else records no `reservation_id` and adds nothing (FR-RES-23). The event alone is not
enough to say which reservation a check-out packs, because an event name is free text and can repeat.

Taking gear that is already out is a `checked_out` whose payload names the check-out it `supersedes` (FR-OUT-12). That
is how replay tells a transfer from a conflict: the conflict rule (FR-OFF-10) fires on two check-outs from different
devices with no check-in between, unless the later one says it saw the earlier. Someone who scanned an out item and
tapped Take over or Transfer to… saw it; two phones offline in two lockers did not.

Replay records a conflict on the item and never clears it; the log is not the place for a verdict. A conflict is open
while its later check-out is still the item's current movement and nobody has reviewed it. A check-in or a transfer
closes it by moving on. Reviewing it, on the Conflicts screen, records one `field_changed` on the item,
`reviewed_movement`, naming that check-out: the holder stands, the movements are untouched, and the screen shows both
versions in words until one of those happens (FR-OFF-10).

Notes ride on the item, not the movement, as `note_added` events. One that belongs to a movement carries its
`movement_id`, so it can be shown under the right check-out and still be corrected later by `note_corrected`
(FR-OUT-16). Movement events themselves carry no note text.

The one thing on a movement that can be put right is the event it was recorded under, by an appended `event_corrected`
naming it (FR-RES-17). Replay carries the item's last movement only, so a correction to that one lands in state and
decides what the item is out under; a correction to an older one is read back from the log, where the history is. The
check-out itself is never rewritten, the same rule as a note (FR-OUT-16). The item page corrects the movement that has
the item out (FR-OUT-41), unless it packs a reservation, which sets its event.

The access history on an item page (FR-INV-09) is read from a log: the server's, when there is signal, and otherwise the
90 days of events the device holds (NFR-DATA-03). One render path draws either, so the rows do not change shape when the
signal does; only the note under them does. See [History](#history).

## Repairs

A ticket is a `repair` entity: `created` with the item it is against and a description (FR-REP-01), by anyone signed in
(FR-REP-02); an edit cannot blank the description. Its state is a field, moved by `field_changed` through open, in
progress, resolved and won't fix (FR-REP-03); replay opens it open, so a device sends no state. Comments are the same
`note_added` and `note_corrected` as an item's notes (FR-REP-06). Cost, time and parts go in a comment; there are no
fields for them. A User's delete is checked for others' work before it is written (FR-REP-12), so a comment that lands
at the same moment does not stop it.

Open means open or in progress. An item with an open ticket is flagged in the list, on its page and on the scan card,
and the flag warns without blocking (FR-REP-05, FR-RES-08). Closed tickets stay on the item (FR-REP-04): the list on the
item page is read from state, not from the 90 days of history the phone holds.

A problem typed on the scan card is recorded after the movement, as a second event, so a check-in and the ticket it
raises are one flow (FR-OUT-09). A ticket takes photos the same way an item does (FR-REP-01); see [Photos](#photos).

The repair report (FR-RPT-02) is the open list followed by a history over a date range, both derived on the phone from
the tickets it holds. Days are calendar days where the group is. With signal the list is built from every `repair` event
the server holds, so the range reaches back as far as the log; without it, as far as the phone's copy does, and the
phone says so under the list.

## Reports

The first report, what is out and who has it, is derived on the phone from local state. It needs no network and no
server query. Items are grouped by event, then by holder. The overdue period is one group setting; there are no per-item
due dates. Days out is the whole days since the check-out, rounded down.

Missing is a field on the item, not a status (FR-INV-19). An item can be out and missing: the check-out is still true,
and nobody knows where the gear went. It drops off what-is-out, and the next scan or check-in clears it, because either
one means the item is in someone's hand. Retire is for gear written off; missing is for gear that is only lost.

A stock check (FR-RPT-09) records no event. The phone knows which shelf it is at only because a person picked it, and
"in but not at home" is true for the length of the walk and no longer: the next check-in puts the item wherever the
person puts it. So the walk is a device setting — where, and what has been scanned there — and the two lists, misplaced
here and not seen yet, are computed against state as the person goes. Each scan does clear missing, and that is an
event. Browsing by location (FR-INV-10) is the same question at rest: what state says belongs on each shelf.

## Reservations

The app and its guide say "event" (FR-RES-34). Code, event types, payloads, the API and the assistant's tools say
"reservation", because older app builds sync on those names. Requirements and stories keep the word too.

A reservation is one entity: `created` with the event name, its days, the units it names and the generics it wants so
many of (FR-RES-01, FR-RES-13). Event and dates are `field_changed`, one per field. The server refuses an edit that
blanks the name; only the app and the assistant check an edit's dates. Cancelling is a field, so the record stays.

The gear list is edited one line at a time: `item_added`, `item_removed`, `quantity_changed` on a generic line. Never
the whole list. Two phones packing one camp offline each scan an extra (FR-RES-07); a whole-list write would keep one
and drop the other, and per-line events keep both. Linking gear already out (FR-RES-17) is one of these plus an
`event_corrected` on the movement, the same shape as a note correction (FR-OUT-16).

The days are calendar dates, `YYYY-MM-DD`, not timestamps. A camp starts on a day, not at an instant, and text order is
date order. "Today" is the day in America/Vancouver, computed on the device (NFR-DATA-12). Overlap is inclusive: two
camps that share a day share the gear.

**Packing records nothing of its own.** An item is ticked off when it is out under a check-out that named the
reservation's id, which the item's last movement carries as `reservation_id`. Not the event name: an event repeats year
to year (next year's "Fall Camp"), and would read a new reservation as already packed on day one. A scan outside the
reservation's session, with no `reservation_id`, does not count. So the remaining list is derived from state, a reload
loses nothing, and two phones packing one camp agree as soon as they have synced. For a generic, any unretired unit of
it checked out for the reservation counts, except one the reservation names, which is its own line. Finishing the
session records nothing either: the reservation is a plan, and the movements are the record.

A check-out under an event name that no reservation takes records a `created` reservation for today first, on the device
and offline (FR-RES-38), and the move links to it. It happens in the check-out itself, so a typed name, a calendar
suggestion and the last one used all behave the same, and no replay rule is involved. A check-out that joins a
reservation which ended in the last seven days with its gear still out appends an ordinary `field_changed` on `ends`
(FR-RES-39), unless any added day would clash with another reservation. Two phones offline may each create one of the
same name; the two stay. Correcting the event of such a check-out (FR-OUT-41) appends an `event_corrected` that names
the new reservation, found or made the same way (FR-RES-40), and an `item_removed` on the old one when its `item_added`
follows the check-out in replay order, so only what the check-out added is taken back. The assistant's `check_out` and
`correct_event` do the same. Older app builds still make unplanned events, so the next paragraph stays.

An event with gear out under it and no reservation can become one (FR-RES-28). The event names match as the suggestions
do (FR-RES-26). The day an item went out is the first check-out since its last return, read from the log, since a
transfer moves `since` on; past the log's reach, the current movement's day. An item is left out if it packs a live
reservation, or went out on the dates of a live reservation of that name or in the week before them: It's with us on
that one links it, so last year's camp does not hide this year's. Within one name, a gap of more than seven days starts
a new row, so gear still out from last year is not dated with this year's (FR-RES-33). A pool is read through
`pool_lots`, which replay keeps per holder and check-out: its event, reservation, day and remaining count. A return
names no event, so it comes off the holder's oldest lots. That rule lives only in replay, so changing it rewrites
nothing in the log. A new derived field, or a change to a replay rule, needs `gear-admin rebuild` on the server after
the deploy, and `SNAPSHOT_VERSION` in `store.ts` makes each device fetch a fresh snapshot. Counts on a pool join the new
reservation as a quantity line, and It's with us offers only a pool's counts under the reservation's own name. It offers
no gear checked out or handed over after the reservation's last day. The new reservation is a `created` naming each
item, then one `event_corrected` per item, as FR-RES-17 does. Units are named one by one, not as a generic line. An item
that fails to link stays on the list, unpacked, with It's with us to try again.

Conflicts are checked on the device, against the state it has (FR-RES-05, FR-RES-15). Two phones offline can both save
clashing reservations; both land, and the reservation page then names the clash. That is the same trade as the in-use
check on locations, and as rare.

## Scanning

No browser on iOS implements the BarcodeDetector API, and the experimental flag from iOS 17 does not work on iOS 18. So
the decoder is WebAssembly, running frames pulled off a `getUserMedia` video stream.

Keep the camera and the decode loop alive across scans rather than tearing them down per item, so the cost is paid once
per session and not once per tent. The one exception is leaving the app: iOS stops the capture, so the camera is
released while the page is hidden and reopened when it comes back.

Decode only the part of the frame around the target box, with half again its size as room. The video is shown with
`object-fit: cover`, so a portrait screen cuts a wide band off each side of the landscape frame; decoding the whole
frame read stickers that were not on the screen. Aiming is the person's way of choosing an item, and the crop makes that
choice stick.

### What M0 measured

This was the highest-risk piece in the build. It is no longer. Two iPhones, indoor light, codes printed on plain paper,
zxing-wasm decoding a 640px-wide frame in fast mode:

|                                        | Newer phone, Safari     | Older phone, Chrome               |
| -------------------------------------- | ----------------------- | --------------------------------- |
| Time to acquire — median / p90 / worst | not captured            | 0.13 / 0.63 / 1.58 s over 41 aims |
| Ten codes back to back                 | 4.0 s, worst gap 1.33 s | 2.5 s, worst gap 0.63 s           |
| Decoder CPU per frame — median / max   | 3 / 6 ms                | 7 / 37 ms                         |
| Decode attempts per second             | 30.0                    | 23.4                              |
| Frames yielding a code                 | 96%                     | 87%                               |
| Camera dropouts                        | 0                       | 0                                 |

The gate was two seconds for a single scan, and a camera that survives a session. Worst single acquisition was 1.58 s,
and neither device dropped the video track. NFR-USE-02's ten-in-a-row is met with room to spare.

The headroom matters as much as the result. Decoding costs under a fifth of the frame budget even on the slower phone,
so `tryHarder` and a 960px decode are both affordable when conditions get bad. Spend them there, not by default.

**Still untested:** an unlit locker, gloved hands, and scuffed or wet stickers. Those were the reasons for the spike and
they remain open. Anything involving real label stock is waiting on the stock itself; paper does not gloss, scuff or wet
the way a sticker does. What M0 settles is narrower and worth stating exactly: decoding is not the bottleneck, and the
WebAssembly route works on iOS. NFR-USE-01's 5 seconds covers the whole scan-to-confirmed-move loop, most of which is a
person handling a tent, and no bench test reaches that.

### Native scanner

The iPhone app ([Store wrapper](#store-wrapper)) scans natively, with AVFoundation. Browsers keep the WebAssembly
scanner, and the app falls back to it if the plugin is missing or the native camera fails to start.

**Gate.** It was to be built only if one of these happened:

- The app misses the 2 s bar on a real iPhone (M11).
- The unlit-locker test fails, and a torch would fix it. The web camera API on iOS gives no reliable torch control.
- App Review rejects the app under guideline 4.2, and a native feature would answer it.
- What happened: the web view's camera on iOS. It showed a narrow, letterboxed picture for a moment on opening, and a
  black or lost picture after leaving the app and coming back. Fixes on the web side did not hold.

**What it is.** `ScannerPlugin.swift`, beside the print and link plugins. A capture session on the back camera with a
metadata output for QR, its detection limited to the target box with the same room as the web (`rectOfInterest`). It
uses the phone's multi-lens camera where there is one, so a code too close for the wide lens hands over to the
ultra-wide (macro), and zooms so a code fills the target at the wide lens's closest focus, with focus and exposure on
the target. The session stays up across scans; a pause freezes the picture, stops codes and puts the torch out. It
restarts itself after the app is left or the session is interrupted, and retries once after an error. A page reload
resets it. It offers the torch. It drops repeats of a code inside the same window as the web, and the page takes each
code exactly as a web decode, so what happens after a scan does not change.

The picture sits behind the whole web view, at the viewfinder's place, on a navy backdrop that fills the screen. (Inside
the web view's scroll view it did not show at all.) The page checks the viewfinder's and target's place on screen each
frame, and sends it when it changes, as on a scroll or a keyboard pan. While scanning, the web view and the page are
see-through, so the target box, hints and item card stay HTML, on top. A screen whose viewfinder goes away, as under the
menu, stops the scanner and starts a new one when it comes back.

Later, perhaps: VisionKit's data scanner also fits the app's floor of iOS 16.4; try it and keep the faster.

**What it costs.** Two scanners to keep working, and more Swift for whoever inherits the code. Measure it against the M0
table before keeping it.

## Codes and labels

Codes are code-first, not item-first (FR-TAG-02). We print sheets of unassigned codes, stick them on gear, and bind each
one by scanning it.

### What the QR contains

A full URL, because a stranger's camera app has to do something useful with it (FR-PUB-01). That URL is printed 400
times onto stickers that will outlive several server moves, so the hostname in it cannot be the server's.

So the URL uses a domain the group already owns, pointed at wherever the server currently runs (NFR-DEP-09). The server
can then move house without reprinting the inventory. The path is the random code; the same URL opens the public page
when signed out and the item in the app when signed in. The address is the group's site address, a setting in the app;
the app appends `/g/<code>` to it to make the URL.

Beside the QR, the label prints that address's host alone, such as `example.org`, reading top to bottom along the
label's height. A finder who cannot scan can still find the group's site, and through it the group (FR-TAG-16).

The cards layout (FR-TAG-19) is for plain paper: 12 cards to a page with no printed cut lines, a blank border inside
each for laminate to seal, and the host on one horizontal line under the QR. Each layout's geometry lives in
`labels.LAYOUTS`.

### Code lifecycle

Code identifiers must not be guessable (NFR-SEC-04), so they are random, not sequential. A code has two states:

- **unassigned** — printed, not yet on anything. Scanning offers create-or-bind (FR-TAG-07).
- **assigned** — bound to an item. Scanning opens it (FR-TAG-06). An item may carry any number of codes: one per bag of
  a tent packed in three, or a new sticker for a lost one (FR-TAG-20). All of them open the item, so a sticker that
  turns up in a field two years later resolves correctly (FR-TAG-05). There is no "replaced" state: a new sticker and an
  extra one are the same event.

A third move, releasing, takes an assigned code deliberately back to unassigned (FR-TAG-14): the sticker is off the
gear, and the printed code is free to go on something else. Nothing else takes its place on the item. Deleting an item
(FR-INV-32) releases every code on it.

**Keep the URL short.** Length costs physical module size, which is what survives a scuffed sticker in a dim locker. In
the label's 1.25in printed box including the quiet zone, at error correction M:

| Encoded                                                         | QR version | Module pitch |
| --------------------------------------------------------------- | ---------- | ------------ |
| `https://www.varju.ca/alex/gear-m0/i.html?c=XXXXXXXXXX` (52 ch) | 4, 33x33   | 0.77 mm      |
| `varju.ca/g/XXXXXXXXXX` (22 ch)                                 | 2, 25x25   | 0.96 mm      |

24% larger modules, for nothing but a shorter path. Decode margin is cheap at design time and impossible to retrofit
once the stickers are on the gear, so the public route is a short path on a short domain (FR-TAG-13).

Size changes in steps, though, not smoothly. What matters is which side of a step a URL falls on:

| Encoded length | QR version | Module pitch |
| -------------- | ---------- | ------------ |
| up to 26 ch    | 2, 25x25   | 0.96 mm      |
| 27 to 42 ch    | 3, 29x29   | 0.86 mm      |
| 43 ch and up   | 4, 33x33   | 0.77 mm      |

That settles a question worth not reopening. `10thrichmond.ca` is 15 characters, so 25x25 was never within reach: even
`10thrichmond.ca/g/XXXXXXXXXX` is 28. The app is served under `/gear`, and `10thrichmond.ca/gear/g/XXXXXXXXXX` is 33 —
the same 29x29 as the shorter path, with nine characters spare. Giving the codes their own route at the domain root
would buy no decode margin at all.

The step at 43 is the one to stay under, and `https://www.10thrichmond.ca/gear/g/XXXXXXXXXX` is 45. Dropping the `www.`
is enough to clear it; dropping the scheme as well leaves real headroom, and is what the shorter example above does. Set
the group's site address accordingly before any sheet is printed.

The iPhone app pulls the other way. It opens a sticker only from an `https://` address on its own server's host and path
(see [deploy.md](deploy.md#linking-the-app-to-your-site)); without the scheme, the sticker opens in Safari, which still
works. `https://10thrichmond.ca/gear/g/XXXXXXXXXX` is 41 characters, under the step at 43, so a group that wants
stickers to open the app can keep the scheme and drop only the `www.`.

**Capitals would buy a step, and we are not taking it.** All of the above is byte mode, at 8 bits a character. QR also
has an alphanumeric mode at 5.5, whose charset is digits, uppercase A-Z and a few symbols — a whole URL, so long as
nothing in it is lowercase. Crockford is uppercase already, so the codes encode that way today; the host and path do
not.

| Encoded                             | QR version | Module pitch |
| ----------------------------------- | ---------- | ------------ |
| `10thrichmond.ca/gear/g/XXXXXXXXXX` | 3, 29x29   | 0.86 mm      |
| `10THRICHMOND.CA/GEAR/G/XXXXXXXXXX` | 2, 25x25   | 0.96 mm      |

The same 33 characters, the same code, the same 50 bits, and 12% larger modules. In that mode 38 characters fit at
25x25, so there are five to spare. A denser alphabet goes the other way: base62 saves a character and loses the mode,
because mixed case forces byte mode back on, and stays at 29x29 with no gain.

The costs are a redirect from the capitalised path to the canonical lowercase one, kept for as long as the stickers
exist, and a sticker that reads in capitals. Settled in September 2026: the stickers stay lowercase at 29x29. A redirect
that has to outlive 400 labels is a standing obligation on whoever inherits this, and 0.86 mm modules are well above the
0.65 mm that cleared M0's bar. Recorded so the question is not reopened by the next person who reads a QR specification.

## Found gear

A stranger who scans a sticker gets the public page and one form: where is it, and, if they like, how to reach them
(FR-PUB-02). The server takes that at `POST /public/codes/<code>/found` and writes a `found_report` event itself, under
the actor `public`. It is on the same log as everything else, so it reaches every phone with the next pull and is read
offline like the rest (FR-PUB-03). The report is the finder's words: a device may not create one, and the only change it
may make is to set `resolved` when someone has dealt with it. The report stays in the log after that, like everything
else.

What is stored is the code, the item it was on at the time, the note, and the contact. The route reads nothing else
about the item and returns nothing but the server time (NFR-SEC-03).

Three rate limits stand in front of it (FR-PUB-04): five an hour per address, three a day per sticker, and thirty an
hour in all. They live in memory in the one server process, which is all there is. The address is the first hop of
`X-Forwarded-For`, because the app sits behind the group's proxy. The form also carries a field no person sees; a
submission that fills it is thanked and thrown away. None of this stops a determined person, and it does not have to. It
stops scripts, and it caps what one bored teenager can put on the log in an evening.

## Server

A single self-hosted instance on a box at a volunteer's house (NFR-DEP-03, NFR-DEP-04). Reachable through an outbound
tunnel rather than a forwarded port, so no home network is exposed (NFR-DEP-05).

Backups are a nightly `gear-backup`: SQLite's online backup API rather than a file copy, because in WAL mode the file on
disk is not the database until a checkpoint lands. Each snapshot is integrity-checked as it is written, which is the one
thing a copy cannot do — it says nightly whether the database is still sound. Thirty days of them are kept
(NFR-DATA-05). The host copies them off-site every night and reports each copy with `gear-admin backup-sent`; the hourly
check in `offsite.py`, run by `periodic.py`, mails the chosen Admins once when copies stop (NFR-DATA-06). Restoring is
in [deploy.md](deploy.md#restoring) (NFR-DATA-07).

### Seeding

`GEAR_DATA/seed.toml`, read by `gear-admin seed` at every start (NFR-DEP-10). TOML because the standard library parses
it and a volunteer can read it. The file holds the first Admin, the group setting, and the mail account, and nothing
else: locations, items, and users beyond the first are made in the app.

Seeding is idempotent. The Admin is created only if no account has that email; the group setting and mail are written
only where the file differs from what is stored, as ordinary events by the server on the Admin's behalf. So a start with
an unchanged file writes nothing, and a start on an empty database writes everything. The Admin's password is in the
file; it is used once, at creation, and a later change in the app is not undone by the file.

The file is a secret: it holds the Admin and mail passwords. It sits in `GEAR_DATA` beside the database, which is
already off the repository, and `seed.toml` is ignored by git in case one is made locally. `seed.example.toml` is
committed with placeholders.

**Inventory is a different file with a different rule.** `src/gear_tracker/fixtures/demo.toml` is committed and ships in
the package: locations, generic items with units, single items, no codes. `seed.toml` opts in with `inventory = "demo"`,
or a path to a file of the group's own. It loads only into a database with no items, and never again: after that the app
is the truth, and a changed file waits for the next wipe. Config is secret and the file always wins; test data is public
and the database always wins. The browser tests load the same file instead of building data by hand (NFR-MAINT-10).

### Accounts

A user is two things, kept apart.

The person — name, role, active — is an entity on the event log like everything else. Inviting, deactivating,
reactivating and changing a role are `created` and `field_changed` events with the Admin as actor, so the audit trail
(FR-USR-05) is the log and nobody is ever removed from it (FR-USR-06). Every `field_changed` carries the old value
beside the new one.

The credential — email, argon2 password hash, sessions, one-time links — lives in server-only tables and never reaches a
device. Twenty phones hold the inventory; they do not need to hold twenty email addresses.

Sessions never expire (FR-USR-07). Sign-in is exchanged once for a long-lived token per device; the app never needs to
reach an identity provider from a locker (FR-USR-08). The token is stored hashed. A deactivated account's sessions are
kept, marked inactive, so a queued push can still land (FR-OFF-06). The first push that lands revokes the session;
nothing else is accepted after that. Its assistant tokens end at once: they never hold unsent work.

Guessing is slowed at sign-in. Wrong passwords are counted per email in a server-only table, `sign_in_locks`, keyed by
the email as typed, not by account: five lock it, and an email with no account locks the same way, so a lock says
nothing about who exists (NFR-SEC-12). An unknown email, or one with no password yet, is checked against a dummy hash
for the same reason (NFR-SEC-19). Each attempt is counted as wrong, in one transaction with the lock check, before any
hashing; a right password then clears the count. So guesses sent in parallel get no more tries than ones sent in turn
(NFR-SEC-26). The lock mail does its reads on its own thread, so a known email's lock takes no longer than an unknown
one's, and goes at most once an hour (FR-USR-30). One address gets 30 wrong or locked sign-ins in 15 minutes, in memory
like the found-report limits (NFR-SEC-18). At most three argon2 calls run at once, so a burst cannot take every thread
(NFR-SEC-20). A new password is checked against a bundled list of common ones, with no network call (NFR-SEC-22).

Invite and reset links are one-time tokens (FR-USR-12). They die after seven days unused; sessions do not expire, links
do. A new email or a deactivation ends unused links. A deactivation or demotion also ends the unused invite and reset
links that Admin made, but not their join links. A new password from a link revokes the sessions the old one opened. A
join already under way when its link is revoked still makes the account.

Deleting your own account (`POST /me/deactivate`, FR-USR-25) is the same deactivation an Admin does, with the person as
the actor. It also revokes the calling session at once. Their other devices keep the final push of FR-OFF-06, then sign
out at their next sync.

The link is always shown for the Admin to pass on. A group that fills in an SMTP account gets it mailed as well
(FR-USR-15): one mailbox at whatever provider the group already uses, an app password rather than the real one, in a
server-only table beside the credentials (NFR-SEC-10). Mailing is never fatal — a refused message leaves the invite made
and the link on the screen. The app sends the server a link with `TOKEN` where the token goes, so the server never has
to know its own public address (NFR-DEP-09). A person can also ask for their own reset link from the sign-in screen
(FR-USR-45). That link is built from the group's site address, not from the request, so the form cannot mail a working
token to someone else's site (NFR-SEC-40). The lookup, the link and the mail run on their own thread, as the lock mail
does, so the reply takes the same time with or without an account (NFR-SEC-36). Five requests an hour per address and
three a day per email, in memory like the other limits. It does not end a lock; the new password does.

A lost or sold phone is revoked on its own (FR-USR-14). An Admin sees the devices a person is signed in on and ends the
sessions of one; the account, its other phones and its events are untouched. Anyone sees their own devices in Settings
and revokes one there the same way (FR-USR-17); an Admin does it for anyone under Users. The phone keeps its copy of the
inventory until it next tries to sync, is refused, and signs itself out. What sits on it until then is behind the
phone's own lock (NFR-SEC-06). Invite and reset links open `/join` in the app, which sets the password and signs that
phone in.

The first Admin is made at the keyboard with `gear-admin create-admin` (FR-USR-13). `gear-admin reset-link` is the way
back in when every Admin has lost their password, and `gear-admin unlock` when every Admin is locked out; the keyboard
is the credential.

User changes come only through the accounts API, never as events pushed from a device. That is where the last-Admin rule
(FR-USR-03) and the role check live, and it is why they hold. Events the server originates carry `device_id = "server"`
and their own `device_seq`, under the same rules as any phone. A sign-in, join or redeem refuses `server` and any ID
starting `mcp-` (the assistant's) as a device ID.

## Assistant access (MCP)

The MCP server is the same FastAPI process, answering at `/mcp` over Streamable HTTP, using the official Python SDK,
pinned. One process to run; nothing new to deploy. It is stateless and replies in plain JSON, so there is no session to
keep and no stream for a proxy to buffer. Calls are rate limited per token, generously, by the same `RateLimit` the rest
of the app uses.

**A token is a device.** "Connect an assistant" in Settings opens a session whose `device_id` is `mcp-<ulid>`, and shows
the token once. Everything that already works for a phone works for it: it is in the device list, it is revoked the same
way, and a deactivated user's token dies with the account. Middleware resolves the bearer token before the SDK sees the
request, so a bad one is a 401. A phone's token is refused too, with a 403: its `device_seq` belongs to the phone, and
the server must not hand out numbers alongside it. No OAuth until a client forces it (FR-MCP-07).

**A write is a push.** A tool call builds events server-side with the session's `device_id` and a `device_seq` the
server keeps per MCP device in a `device_seq:<device_id>` meta row, seeded from the log. It reserves the numbers and
pushes the batch in one write transaction, so a tool call stores all its events or none. Through `sync.accept`, the
entity rules, validation, attribution, and drift checks all apply, and history reads "this Scouter, via the assistant".
There is no second write path, and `/sync/push` refuses an `mcp-` device.

**A read is derived state.** Tools read what `bootstrap` already serves, plus recent movements for one item. The readers
live in `views.py`, a Python twin of the client's `inventory`, `reservations`, `reports` and `repairs` modules.

**Conflicts move to Python too.** Reservation clashes are checked on the device today. An assistant needs the answer in
the reply, so `conflicts` gets a Python twin with shared vectors under `vectors/reservations/`, the same arrangement as
replay. A reservation tool that hits a clash refuses to save and names it, exactly as the app does.

**An Admin's token unlocks an Admin's work too** (FR-MCP-10): users, mail, group settings, locations, categories,
printed codes, CSV import, deleting an item, and merging duplicates. Each tool calls the same accounts.py, mail.py,
codes.py or inventory_csv.py function the app's own endpoint calls, so there is no second write path for these either.
Most of that reuse also gets the refusal for free: `accounts._require_admin` is the same "Admins only" the endpoint
raises. Locations, categories and merges are events, so the sync layer gates them by role the way it gates `setting`: a
`location` event, a `category` rename or delete, or an item's `merged_into` from a User's device is rejected. Anyone may
create a category, as the item editor allows. The MCP tools call `accounts._require_admin` as well, so the refusal reads
the same as the app's.

**Everything the app does, bar one.** Each capability in the app has a tool (CLAUDE.md). The one left out is deleting
your own account (FR-MCP-31). A photo goes either way as base64, saved through the same `photos.save` as the upload
endpoint. A stock check is one call: the items seen go in and the answer comes out, since the app's check keeps nothing
on the server either.

## Public pages

The only unauthenticated surface: scan a code while signed out, see the group name and how to make contact, never the
item's own name (NFR-SEC-03). Report it found. Nothing else — no member names, no prices, no history, and no check-in or
check-out (FR-PUB-06).

One route answers it, `/public/codes/<code>`, and it names the fields it returns rather than filtering an item down.
Nothing about the item is read, so a field added to one later cannot arrive on the public page by accident.

The contact route is a group setting. A sheet of codes will not print until it is set: a sticker becomes a public page
the moment it goes on gear, and one with no way back to us is no use to whoever finds the tent.

Rate-limited, because it is the one door anyone can knock on.

The privacy policy, `/privacy` (FR-PUB-07), is the one other page with no sign-in. It reads no records. The server
writes it as plain HTML rather than a client route, so it opens from an outside link with no script and no service
worker. The text is in `privacy.py`, the same for every group; the group's name and its mail From address are filled in
on each request.

## Testing

Real dependencies, no mocks. SQLite is fast enough that a fake would cost more than it saves: a full migration into a
fresh temporary database takes 1.5 ms, and 10,000 event inserts in one transaction take 12 ms. Database code is tested
against the database.

Three layers, in ascending cost:

**Pure functions, no database.** The clamp and the replay comparator described in [Ordering](#ordering) are pure. They
carry the combinatorial load — hundreds of cases, microseconds each.

**Real SQLite for anything that touches the log.** `seq` assignment inside the insert transaction, idempotent insert on
event id, append-only enforcement, rebuild-from-log. Each test gets its own migrated file under pytest's `tmp_path`. If
setup ever shows up in a profile, copy a pre-migrated template instead; that is 0.8 ms.

Use a file, never `:memory:`. An in-memory database silently ignores `journal_mode = WAL`, so any test about locking,
`busy_timeout` or concurrent readers would pass against settings we do not ship.

**Shared JSON vectors.** Events in, derived state out, run from both the Python and TypeScript suites — see
[Why not a sync framework](#why-not-a-sync-framework). They are data, not code, so they cost almost nothing in either
place, and they are the only thing keeping the two replays honest (NFR-MAINT-04).

`make coverage` reports line and branch coverage for the server and client unit tests, not the browser tests. HTML lands
in `coverage/python` and `client/coverage`. Floors fail CI only: `make coverage-floors` for the server,
`client/vite.config.ts` for the client. Raise them by hand when coverage has clearly grown.

### Browser tests

These are the ones that cost seconds rather than milliseconds: a service worker, a real browser, and an offline toggle.
Keep them few — one per risk, not one per feature. Cold start offline, scan-to-move, and offline merge earn one each.
IndexedDB does not need a browser: the client suite runs the store against an in-memory implementation of the same API.

The server side of sync does not need a browser. Test it through real HTTP, in process, against a real SQLite file. That
covers most of what a browser would otherwise be asked to prove.

Browser tests get their own `make` target, separate from `make check`. CI runs both.

Three Playwright projects run the same build: `phone` (Chromium as a Pixel 7: shell, scan, a11y), `iphone` (WebKit as an
iPhone 14: shell, a11y) and `desk` (desktop Chromium: desk, a11y). Scan stays on Chromium, which has the fake camera.
`make e2e` runs the three at once, each against its own server, port and fresh database. A bug seen only on iPhone gets
its browser test in a spec the `iphone` project runs. Install the engines with `npx playwright install chromium webkit`.

One of them is an accessibility audit: axe runs WCAG 2.2 AA checks on the main screens against the real build
(NFR-A11Y-01). It runs in the browser because contrast needs real layout. What axe cannot judge, focus order and whether
a screen reader makes sense of the check-out flow, stays manual (NFR-A11Y-04).

### What stays manual

The real-phone-in-a-real-locker test (M7), and everything waiting on label stock. No suite reaches those.

## What we are not building

- A sync framework. See above.
- A client-side query engine. 500 items fits in memory.
- Postgres, for now. Revisit if concurrent writes become real.
- A native rewrite. NFR-DEP-01 rules it out. A store wrapper around the same client is a Could, and a prototype is
  built; see [Store wrapper](#store-wrapper).
- Background sync as a design assumption. iOS will not honour it.
- Automatic conflict resolution. Where time cannot settle it, a person does.

## Build order

1. **Spike the iOS scanner.** Everything else is reworkable; this is not.
2. Event log and derived state, server-side, with tests (NFR-MAINT-04).
3. Sync bootstrap, push and pull, including the offline merge case.
4. The scan-to-move flow, end to end on a real phone.
5. Labels, reservations, repairs, reports.
