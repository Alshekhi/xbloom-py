# Changelog

## Unreleased

- **A held session is ready once the machine answers.** `XBloomModeListener`
  sent its handshake once and said `ready` whether or not it was taken; the
  machine then ignored every command and sent nothing for as long as the
  session was held. The handshake is now sent again until it is answered, and
  a session that never gets an answer ends with `failed`, `connection_lost`.

- **An error answer to a recipe step is a refusal.** Some machines answer a
  step of a brew with a notification of its own, 52000, instead of the step's
  code. It was ignored, so the step was re-sent and reported as unanswered; it
  now raises `CommandRefused` with the reason `command_error`.

- **A scaled recipe says its own ratio and grind.** `brew_scale.scale_recipe`
  left `ratio` and `grind_size` at the source's values on a recipe
  `recipe_build` made, so a saved copy failed `validate_recipe`.

- **A pour is at least 1 ml.** `validate_recipe` took 0 ml, which the machine
  reads as a pause of a minute or more; `encode_recipe_blob` now leaves such a
  pour out.
- **Removed: `ota`.** The firmware writer addressed a service the machine does
  not have and left off the end of the transfer, so it could not have finished
  an update. Use the xBloom app; `cloud.firmware_check` still says when there
  is one.

- **Firmware release notes are read.** `cloud.firmware_check` looked for them
  under names the reply does not have.

- **A recipe in the validator's names grinds.** `normalize_recipe` fills
  `grinder_size` and `rpm` from `grind_size` and `grinder_speed_rpm` too; one
  with only the latter was brewed with the grinder off.

- **A cloud answer that is not a JSON object is an `XBloomAnswerError`**,
  an `XBloomAPIError`. A page
  or `null` came out as whatever error reading it raised.

- **An app recipe at a ratio between the half steps is valid.**
  `validate_recipe` compared its pours with the rounded ratio, so one at
  1:16.2 was refused for its volumes.

- **A client that connects again hears the machine.** What it knew of the
  earlier connection was kept, so it did not subscribe again.

## 0.8.0 — 2026-12-18

Pour temperatures are held to the settings the brewer has: RT, BP, and whole
degrees from 40 to 95.

- **One rule for a settable temperature.** `spec.brew_temp_is_settable(t)` is
  true for `ROOM_TEMP_C` (20, RT), `BOILING_POINT_C` (98, BP) and whole degrees
  within `spec.BREW_TEMP_DEGREES_C` (40 to 95). `spec.brew_temp_snap(t)` gives
  the nearest of them: 96 and 97 become 95, 21 to 39 become 40.
- **`validate_recipe` refuses a temperature the brewer has no setting for.**
  It accepted anything from 20 to 98, which let 30, 96, 97 and 90.5 through.
  The error key is still `temp_out_of_range`.
- **`recipe_build.build` snaps onto those settings** and reports the change.
  Its automatic pour temperatures never go below 40, and a field given as NaN
  counts as not given instead of raising.
- **A one-off brew temperature.** `brew_scale.with_first_pour_temperature`
  puts the first pour at a temperature and moves the other pours by the same
  amount, within 40 to 95, so a recipe that cools over its pours still does.
  RT and BP stay settings, and the original recipe is not changed.

## 0.7.0 — 2026-12-15

A brew's link that drops or goes silent is noticed, a device that is not the
machine is refused, and the machine's own settings report is read.

- **A dropped link ends the wait.** `XBloomBleClient` takes bleak's disconnect
  callback: `wait_for_completion` returns as soon as the link drops instead of
  waiting out its window, and `link_lost` says so. A drop inside the connect's
  own retries, or a late callback from an earlier link, is not counted.
- **A silent link counts as lost.** The machine sends its water total about
  every 200 ms while a client holds it, but a link through a Bluetooth proxy
  can stay up after the frames stop. `wait_for_completion` now treats
  `LINK_SILENT_S` (15 s) without a frame as a lost link and lets go of it. A
  held session does the same while its host calls `watch_for_silence(seconds)`.
- **A device that is not the machine is refused.** A connect that lands on a
  device without the machine's FFE2 characteristic calls `on_wrong_device`
  with its address and raises `NotTheMachine`, so a host can stop using an
  address a Bluetooth proxy attached the machine's name to. A held session
  reports it as `machine_not_found`.
- **Status over a held session.** `packet_handshake()` builds the 8100 frame,
  and `XBloomModeListener.read_status_snapshot()` returns the status reply over
  the held link. Overlapping reads share one reply.
- **Frames after a lost continuation are kept.** When the rest of a split
  frame never arrives, the complete frames behind it are no longer dropped
  with it.
- **The settings report.** `RD_UNIT_CHANGE` (8015), sent when settings are
  left in the machine's own menu, decodes to `weight_unit`, `temp_unit` and
  `water_source`, named as in the status reply. `RD_ErrorLackOfWater` (40522)
  reads its full value and reports nothing for a value it does not recognise.
  Contributed in [#1](https://github.com/Alshekhi/xbloom-py/pull/1).
- `RD_MachineInfo` (40521) is described as the status reply it is: sent once
  per handshake, never periodically.

## 0.6.1 — 2026-11-26

- **Bypass values survive a save with bypass off.** `recipe_to_cloud_body`
  sent `bypassTemp` and `bypassVolume` only while bypass was on, so updating
  a recipe that had bypass off erased the values the xBloom app keeps with
  it. They are now sent whenever the recipe has them.

## 0.6.0 — 2026-11-19

The low-water switch and the water a brew has poured can be read, and the
heartbeat reports its units with the spec's own codes.

- **The low-water switch.** `RD_ErrorLackOfWater` (40522) now decodes to
  `water_enough`: `1` while the tank reads water, `0` once the switch trips.
  The machine sends the same frame both ways, so the value is what says which;
  before, only the frame was reported.
- **Water poured, in millilitres.** `RD_WATER_VOLUME` (40523) decodes to
  `water_ml`, the water the brew in progress has poured; the raw value is
  millilitres × 1000. **The decoded number changes:** it was 1000 times too
  large before.
- **The water reserve.** `spec.WATER_RESERVE_ML` (270) is the water the
  firmware counts on having left when the switch trips; it refuses a recipe
  that needs more while the switch already reads low.
- **Temperature unit codes.** The heartbeat's `temp_unit` is now `"c"` or
  `"f"`, the keys of `spec.TEMP_UNIT_CODES`, as `weight_unit` already was.
  **It was `"C"` or `"F"`.**

## 0.5.0 — 2026-11-09

The community recipe hub, and the xBloom app's Trending, For You and Tea
recipes, can be read.

- **Community recipe hub.** `XBloomCommunityClient` searches and reads the
  recipes shared on xBloom's community hub, with no account. `search()`
  filters by keyword, machine, coffee or tea, official or community, origin,
  varietal, process, roast, flavor and cup type, each named as `criteria()`
  lists them or in English, and sorts by date, likes or downloads; `detail()`
  adds the description and pours. `language="zh"` or `"ar"` has the hub
  answer in Chinese or Arabic. Each recipe's `share_url` opens the complete
  recipe through `XBloomClient`.
- **The app's Recipes tab:** `XBloomCloudClient.trending()`, `for_you()` and
  `tea_recipes()` (and the same on `XBloomCloudSession`) read Trending, For
  You and Tea as the xBloom app shows them. Trending and For You need no
  account; signed in they follow the account. A name's garbled no-break
  space ("Â ") is mended.
- **The source archive carries the package only:** `src/xbloom`, the README,
  LICENSE and CHANGELOG.

## 0.4.0 — 2026-10-02

A recipe can be sent ahead over a held connection and started separately, and
frames the machine splits across two notifications are no longer lost.

- **Brew over a held session.** `XBloomModeListener.send_brew()` sends a recipe
  brew's steps over the session the listener already holds, each only once the
  machine accepted the last, and never execute after a refused or unanswered
  step. A host holding a session no longer has to close it and open a link of
  its own.
- **Prepare and start separately**, as the official app does on its two taps:
  `send_prepare()` sends bypass+dose, set-cup and the recipe; `send_start()`
  sends execute. `packet_quit_recipe()` builds the app's command for dropping a
  recipe that was sent but not started.
- **Frames split across two notifications are joined.** The machine carries a
  frame that does not fit in one notification over into the next, and each
  notification was split on its own, so both halves were dropped (seen
  2026-09-30 on V12.0D.500, weight and water frames). `NotificationAssembler`
  keeps the start of such a frame and joins it to the next notification,
  keeping the result only if its checksum holds. `XBloomBleClient` and the mode
  listener each use one per link.
- **Each brew step waits 3 s and is re-sent at most once.** Over a Linux host's
  adapter the machine answers in about 1.6 s, past the app's 1.5 s wait, so
  steps were re-sent up to three times and the extra answers queued ahead of
  the next step's.
- **New frame names:** `NOTIFY_BREW_PAUSED` (40515) and `NOTIFY_BREW_RESUMED`
  (40516) for a pause and resume sent over Bluetooth; `NOTIFY_GRINDER_PAUSED`
  (9009), `NOTIFY_BREWER_PAUSED` (9010) and `NOTIFY_MACHINE_RESUMED` (9011) for
  one made with the machine's knob; `NOTIFY_BREW_ABANDONED` (40513) for a brew
  left for the home screen. A finished brew sends 40511 and 40512 instead.

## 0.3.1 — 2026-09-20

Refusals are read by the bit they set, two of them were misread, and an
expired cloud session was not recognised at all.

- An expired session is reported two ways: `code` 10001, and `resultCode`
  20003 with the message in `info` and no `code` at all. Only the first was
  read, so the second raised an ordinary API error — the session never
  re-logged in, and a caller served its cached data instead (seen on a live
  account 2026-09-21, failing for hours while the integration still showed
  the account as signed in). `resultCode` is read now, and both codes make
  the session log in again on its own.

- A reply's error field is matched **bit by bit** (`spec.refusal_for`), not as
  an exact value. The firmware ORs conditions into one field, so a pair such as
  `0x400040` matched nothing and was read as an acceptance — a flaw both
  official apps share.
- `0x100000` is the firmware's post-power-loss gate, `not_ready`: it runs
  before any command but the handshake and refuses everything until the
  machine's restore latch is consumed on its standby screen. It had been one of
  the "busy" codes, and a busy refusal answering a re-send counts as
  acceptance, so three brews were reported as started while the machine ground
  nothing (measured 2026-09-20; the code appears nowhere else in fifteen days
  of logs). Only the codes in `spec.RESEND_MEANS_TAKEN` are read that way now.
- `0x200000` is that gate's second latch, `restore_incomplete`, not a busy
  code. It stays tolerated on a re-send: a brew answered with it went on to
  grind, pour and finish, so its first copy had been taken.
- `0x001000` is the refusal the back-to-home handler sends off the home screen.
  Neither app lists it, so it too read as an acceptance.
- Which refusals may be read as "the first send was taken" is decided **by
  code** now (`spec.taken_on_resend`), not by reason. One reason covers nine
  codes and only `0x800000` is confirmed to be the busy one; another of the
  nine is the power-loss gate refusing on a different screen. An unproven code
  read as acceptance is the whole shape of the bug above.

## 0.3.0 — 2026-09-19

Fixes lost frames, and brews that went ahead after the machine refused a step.

**Changed behaviour:** `brew()` and `write_confirmed()` now raise
`CommandRefused` when the machine refuses a step, and `brew()` raises
`CommandUnanswered` when a step gets no reply. Both used to carry on. Code that
calls them should catch these and report the brew as not started.

- Under load one FFE2 notification can carry a weight reading, a water reading,
  a command echo and a brew event back to back. Only the first frame was
  decoded, so `RD_ENJOY`, the grinder starting, pours and command echoes behind
  it were dropped: a finished brew could time out, and the heater frame could
  be read as the pours beginning while the grinder was still running.
- `split_notification()` walks the frames by the length each one declares, and
  both notify handlers now handle every frame in order. A trailing frame cut
  short at the notification's size limit is dropped.
- A refused command is answered with its own code, just like an accepted one;
  the refusal is an error code in the reply. It was never read, so any reply
  counted as acceptance, and a step with no reply at all was passed over — so
  `execute` could follow a recipe the machine had refused and grind at a stale
  size. `write_confirmed` now raises `CommandRefused` for the codes the official
  app treats as refusals (`spec.REPLY_REFUSALS`), and `brew()` raises
  `CommandUnanswered` for a step that gets no reply, or when replies cannot be
  read at all, rather than falling back to fixed delays. `execute` is only sent
  once the recipe is accepted.
- `read_status_snapshot()` sends its wake-up handshake confirmed and re-sent,
  like any command. A machine asleep can miss the first frame, and the single
  unconfirmed nudge then left a status refresh with nothing to read.
- A client given a Bluetooth device without a name — one a host found by
  address — names it by its address in the logs, not `<BLEDevice>`.
- `spec.FIELDS["brewer_volume_ml"]` is the standalone brewer's range, 30-500 ml,
  from the official app's brewer screen. `build_brewer_standalone_frame` refuses
  a volume outside it: the pour stops when the flow meter reaches the target,
  so a target of zero gives it nothing to stop at.
- A mode-listener session can carry discrete commands: `send_confirmed()` waits
  for the machine's answer and raises `CommandRefused` like a one-shot command,
  so a host holding a session no longer has to open a second link — which tore
  the session down. A session whose link drops, or whose write fails, now ends
  itself as a failure with reason `connection_lost` instead of looking alive
  until its idle timer.

## 0.2.0 — 2026-08-30

Adds `recipe_build`, the layer that turns loose recipe fields into a recipe the
machine will accept.

- `build()` takes whatever a caller has — a recipe read off a web page, or one
  described out loud — and snaps every field onto the grid `spec` defines
  rather than rejecting it, returning the adapted recipe alongside a
  plain-language list of what it changed and the validator's verdict.
- `auto_fill_pours`, `redistribute_pours` and `assemble` are the pieces a
  form-driven recipe editor needs. They previously lived as private methods on
  the Home Assistant integration's options flow, where nothing else could reach
  them — which is why a second, drifting copy of the rules had grown in a
  downstream consumer.
- Machine limits and brewing preferences stay separate. `spec` says a pour may
  pause 0-59 seconds and the validator enforces exactly that; the ten-second
  pause floor, the sixty-second bloom window and the 3.0 ml/s default flow are
  preferences that shape `build`'s defaults only, and `apply_brew_defaults=False`
  turns them off.

## 0.1.3 — 2026-08-27

Documentation only; identical to `0.1.2` as software. A release exists because a
project description on PyPI is fixed at upload and can only be changed by
publishing again.

## 0.1.2 — 2026-08-27

First release.

- BLE protocol: frame encode/decode, ACK-gated send/confirm, packet builders,
  recipe blob encoding
- `spec`: machine constants centralised as the single source of truth, with a
  parity test guarding the values against their pre-refactor snapshot
- Recipe validation, normalisation and scaling
- Arm-gated OTA firmware flashing — see the firmware warning in the README
- Optional cloud account: login, recipe CRUD, firmware version check
- BLE and cloud dependencies are extras, so the package installs alongside Home
  Assistant without disturbing its pinned versions
