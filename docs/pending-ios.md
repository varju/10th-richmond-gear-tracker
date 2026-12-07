# Pending iOS release

App changes since `ios-1.0.5-525` that reach iPhones only through the next release.

## Functional

What the app does differently.

- **Settings** > General calls the app's link field **App Store link** and says it serves iPads as well as iPhones.
- **Make this a counted stack…** also works on a name whose units are all unused, and folds them in; otherwise the page
  says which units are in the way.
- **Open in audit log**, **Add QR code** and other buttons to another screen ask before dropping unsaved changes.
- The menu opens over unsaved changes and keeps them; a link that leaves the screen, or **Sign out**, asks first.
- Every menu link closes the menu, and the one for the screen on show goes back to its top.
- Folds shut during one search no longer stay shut for an unrelated one, even one that starts with the same letter.
- Swipe back is switched once per draft change, not off and on again.
- **Unsent records** no longer offers **Delete**; fix a mistake with the usual corrections.
- A stack's owned count no longer grows when two phones return the same gear or take more than were in; its in count can
  drop below zero instead.
- A phone no longer shows an older change that another phone uploaded late; it fetches a fresh copy and keeps its
  history, waiting check-outs and unsent records.
- A stack's missing count no longer drops when two phones return the same gear; only **Found** or **Write off** changes
  it; the phone fetches a fresh copy on update.
- **Delete for good…** is replaced by "Cannot delete: return it first." while any of a stack, or an item, is out.
- A reset link that no longer works says to sign in with the password from another link, or ask an Admin, and links to
  **Sign in**.
- A photo the server refuses no longer vanishes: it is listed under **records the server refused**, with the reason,
  until **Discard**.
- An event no longer clashes with two events that use the same gear on different days; it clashes only when one day
  needs more than we have, and names only the events on that day.
- Stock check follows a sticker on a merged item to the item it was merged into.
- Two stock-check sightings scanned close together are both kept.
- A photo the server fails to send no longer hides the others on an item or ticket; the count says "could not load".
- Stock check says so when a sighting fails to save, instead of showing "Seen".
- Saving an item's edit form records only the fields changed, so a change another phone made meanwhile stays.
- Leaving an item's edit form with no changes no longer asks about unsaved changes.
- A past event no longer offers **It's with us** for gear checked out after it ended, and **Not returned** no longer
  lists it.
- **Return** on a stack no longer starts on your name when others have some out. It takes yours first, then others' from
  your events, including ones you returned gear from today, then the oldest; pick someone under **Who** to put it
  against them.
- **Unsent records** opens the item a record is about, offline too.
- On the scanner, a move's confirmation stays up for 8 seconds; tap it to open the item, offline too.
- An event named in a clash shows the count for its own busiest short day, not the busiest day of all.
- An event that alone asks for more of something than we have no longer saves; the message says how many we have.
- A search on the home screen shows the count, **Filters** and list that **All items** shows in place of the alerts, and
  Back brings its filters back.
- **Settings** > **Backups**, for Admins, shows the last off-site copy and sets who is mailed when copies stop.
- The scanner re-aims when the camera comes back from a call or other interruption.
- A check-out after an event ended no longer moves its end date out onto days where it clashes with another event,
  including one it already clashed with or one that holds the gear being checked out.
- The **Audit log** loads again when the device comes back online or a sync succeeds, instead of staying on its error.
- Changing an item's categories records which were added and removed, so a category another phone added or removed
  meanwhile stays.
- A category name with a semicolon is refused when added or renamed.
- An event that alone asks for more of something than we have, such as after a unit is retired, says so on its page
  until it ends, and **Events** marks it.
- **Settings** > **Backups** opens the folder the last off-site copy went to, when the host gives a link.
- An event's stack line no longer shows 0 for a moment when stock comes back in.
- An event's stack count goes back to what is still needed after a check-out.

## Chores

- The Scouter guide says an iPad installs the app from the **App Store** link too.
- The Admin guide says a new email stops links already sent.
- Coming back to the front, or window focus, re-reads the stored records before syncing, for the web's second tab.
- Calendar suggestions on the same start date list the earlier end date first.
- The Admin guide says demoting or deactivating an Admin stops the links they made.
- Client packages updated, including Capacitor 8.6.2, the code reader (zxing-wasm 3.1.7) and marked 18.3.0.
- The Quartermaster guide says what to do about an in count below zero.
- The Quartermaster guide says a stack needs every count back and none missing before it is deleted.
- Sync drops a reply another tab overtook, and trims from the stored records, for the web's second tab.
- The Quartermaster guide says how to use **Settings** > **Backups**.
- The Quartermaster guide says **Backups** opens the backup folder when the host gives a link.
