# Changelog

## 1.3.4 (2026-12-21)

### Fixed

- **A refused cloud login no longer takes the station down.** The cloud can refuse a valid login once and take it
  again later. The integration used to answer with a reauth, after which Home Assistant polls no more, so the camera
  and the locks stayed unavailable until the entry was reloaded by hand. A refusal is now handled like an outage: the
  entities stay available on the cached secrets, polling goes on, and the password is asked for only when the refusal
  lasts an hour (the request is withdrawn when the cloud takes the login again). From then on the stored password is
  tried only hourly, and a refused login is never repeated before the next poll, however often the camera or a lock
  needs fresh secrets. A refusal while the entry sets up still asks for the password at once: there are no cached
  secrets yet. The cloud's answer code is logged. A refused lock list falls back to the default opener instead of a
  reauth.
- **The call screen on a landscape tablet shows its controls.** On a touch screen in landscape taller than a phone
  (about 960×600 CSS px, e.g. an Echo Show 8) the video took the full width and pushed Open door, Mic and Hang up
  below the screen. Every touch landscape now puts the video on the left and the controls on the right, as phones in
  landscape already did (card 1.0.1).

### Security

- **The vendor cloud's certificate is pinned.** TLS verification toward the Qualvision cloud was switched off. The
  cloud serves a certificate from a private CA with no hostname, which normal verification cannot accept, so every
  request now requires that exact certificate (SHA-256 fingerprint, valid until 2037) instead. If the vendor ever
  replaces it, the integration reports a connection error and logs an error that the certificate changed; it is not
  treated as a wrong password.
- **The cloud login has its own HTTP session.** It no longer shares Home Assistant's cookie jar. The session belongs
  to the config entry, and Home Assistant releases it when the entry unloads or fails to set up; each config-flow
  attempt uses one of its own and releases it afterwards.
- **Password and door PIN fields are masked** in the setup, reauthentication and options forms.
- **The account e-mail is no longer the entry title** when the station has no name (it is now "Balter EVO 2"), and
  the title is redacted in diagnostics and kept out of the integration's own log lines. Existing entries keep their
  title.

## 1.3.3 (2026-11-30)

### Added

- A quiet author credit (github.com/kleinpimmel) under the call screen's controls and in the card editor; the README
  shows the integration's icon.

### Changed

- New orange brand icon.

## 1.3.2 (2026-11-30)

### Added

- Brand icon (`brand/icon.png`, `icon@2x.png`): Home Assistant and HACS show it for the integration.

## 1.3.1 (2026-11-30)

### Changed

- The project moved to `github.com/kleinpimmel/balter-evo2-ha`; the call card's documentation link points there.

## 1.3.0 (2026-11-30)

### Added

- **A call's microphone can come from another connection.** `balter_evo2/call/start` now also
  returns a `talk_key`; `balter_evo2/call/audio` with that key is accepted from any connection
  while the call lasts. For wall panels whose browser has no microphone (an old iPad): the page
  owns the call (picture, sound, the Talk button) and a helper that records on the device
  itself feeds the audio. The key feeds audio only; it cannot steer or end the call.

## 1.2.0 (2026-11-24)

### Added

- **Call card** (`custom:balter-evo2-call-card`): a door-phone call on the dashboard. A tap on
  the still opens a full-screen call with the live picture, the visitor's voice, your
  microphone (talk / mute), **Open door** while you talk and hang up. A ring (any helper that
  turns on) shows an incoming call with Answer and Decline. The card is served and loaded by
  the integration; there is no resource to add. See the README.
- **Two-way audio.** The station's audio, which arrived with the video and was thrown away,
  now reaches the call; the microphone goes to the station over a second connection (the
  audio channel of the phone app, see docs/PROTOCOL.md).
- WebSocket commands `balter_evo2/call/start`, `heartbeat`, `talk`, `audio`, `extend` and
  `end` (the card's interface).

### Fixed

- **The station stayed held after the viewer left the phone app.** The Home Assistant phone
  app keeps reading a camera feed after its dialog closed or the app went to the background,
  so a live view opened from the camera dialog ran its full 90 seconds. A call of the call
  card is held by the card's heartbeat instead of the video connection: it ends about a second
  after hang-up and within about three seconds of the app going to the background (measured
  on the real station: picture after 0.5 s, station free 1.3 s after hang-up, 4 s after the
  heartbeat stopped).
- A live view showed its first picture only after one and a half to three seconds: the video
  decoder waits for about 32 kB of input. The first keyframe is now shown at once, about half
  a second after the connection is made.

### Upgrading

Update and **restart** Home Assistant (the card and the new commands are registered at
start). Replace the camera's `picture-entity` cards with the call card; for the microphone,
open Home Assistant over https.

## 1.1.3 (2026-11-24)

### Fixed

- **The second door opener was refused and the first one was the wrong one for stations
  wired to lock 2.** The door command carried the lock number and the door-station number
  in each other's place. With one lock that makes no difference; on an EVO 2 with two locks
  "lock 2" went out as "door station 2", which the station does not have. The order now
  matches what the phone app sends (taken from a capture of the app's door button).
  *Door opener* is the app's padlock button, *Door opener 2* its door button.

### Changed

- [docs/PROTOCOL.md](docs/PROTOCOL.md) describes the audio channel and the talk-back
  frames of the phone app. Two-way audio is not implemented yet.

### Upgrading

Update and restart Home Assistant. If your door hangs on the second lock, point your
dashboard button at *Door opener 2*.

## 1.1.2 (2026-11-24)

### Fixed

- **An EVO 2 got only one of its two door openers, and that one was a guess.** The cloud
  names the locks of this model `Channel_1 lock1` and `Channel_1 lock2`; neither was
  understood, so both were dropped without a word and a default "door 1, lock 1" opener was
  created instead. Both locks now get an entity (*Door opener* and *Door opener 2*; a name
  you gave a lock in the phone app is kept). A lock code that is not understood is reported
  in the log instead of being skipped silently.
- **A live view kept running to its full length when the viewer left without closing the
  connection**: a phone app sent to the background, a tablet that fell asleep, a device
  that left the Wi-Fi. Such a viewer keeps the connection open and simply stops reading.
  A viewer that takes no frame for two seconds is now dropped, and the live view ends as
  it does when a viewer closes the picture (measured: the station is free about five
  seconds after the viewer stopped reading).
- **A door command sent to an idle station could be lost without any answer.** It was sent
  as soon as video arrived, together with the setup frames and before the station had
  answered them. The setup frames now go out right after the login and the command waits
  for the station's answer to them and for the picture, which is the order the phone app
  keeps.
- A lock the station refuses to open was reported as "the door PIN is wrong". The two
  answers are now told apart: `01 00` is a wrong PIN, anything else is reported as a
  refusal together with the answer.

### Changed

- The debug log shows every control frame the station sends (type, message id, length,
  first bytes).
- The code is formatted with `ruff format`.

### Upgrading

Update and restart Home Assistant. A station with a second lock gets a new entity
*Door opener 2*; like every lock it should not be exposed to voice assistants (see the
README). Existing entities keep their ids.

## 1.1.1 (2026-11-24)

### Fixed

- **Live view stuttered in the dark or on a quiet picture** (about 4 frames a second
  reached the viewer although the station recorded 15). Small frames arrived in clumps:
  the station holds a small write back until the previous one is acknowledged, and Home
  Assistant's side delayed its acknowledgements. They are now sent at once
  (`TCP_QUICKACK`), and the viewer gets every frame.

### Changed

- A live view that somebody opened now ends one second after the last viewer closed it
  (was four), so the station is free again practically at once.

- The debug log line at the end of a live view says how many frames arrived, at what rate
  the station recorded them and how long the longest gap was.

### Notes

- Every open MJPEG feed counts as a viewer. If a live view keeps running after you closed
  it, something else is still showing the feed: typically a wall tablet or a second
  dashboard with a `camera_view: live` card. Show the live card only on demand (see the
  README).

## 1.1.0 (2026-11-24)

The first version that was run against a real station for longer than a snapshot. It
replaces the guessed parts of the stream parser with the real frame layout and changes how
the camera uses the station.

### Fixed

- **Live view was a broken slideshow.** Frame boundaries were searched for instead of read,
  and the station's audio packets were handed to the video decoder. The picture showed
  blocks and smears and moved about once every second or two. Frames are now cut exactly
  where the frame head says, and only video reaches the decoder: about 18 frames a second,
  no artefacts.
- **The door opener did nothing for up to a minute and then reported a failure.** Two
  causes: every command waited out a 60-second "recovery" pause after the previous session,
  and the station's acknowledgement was lost because the ~830-byte profile frame the station
  sends after the login was read with a one-byte length. The pause is now two seconds (the
  station needs about one) and the acknowledgement is read. An unlock takes about half a
  second.
- **A refused door command was reported as "not acknowledged".** The station answers a
  wrong door PIN with a refusal; that answer is now read and reported as a wrong PIN, and
  "unlocked" is shown only when the station says it opened.
- A still image took several seconds; it now takes about half a second (the first keyframe
  is used as soon as it is there).
- A session that the station opened without video (reconnected to too quickly, or somebody
  else is watching) is noticed and tried once more instead of delivering nothing.

### Changed

- **The camera no longer contacts the station to keep a dashboard picture fresh.** It shows
  a stored still, the last frame of the latest live view, which also survives a restart. The
  option *Refresh the still image after* brings periodic refreshes back for those who want
  them; its default is 0 = never. Before, an open dashboard reconnected to the station every
  90 seconds, which kept the phone app and the indoor monitor out for part of that time.
- **A live view that somebody opened ends a few seconds after they close it**, and in any
  case after the live view length (90 s by default). The video response ends with it.
- *Keep session open* now defaults to 0: the station is released the moment a command is
  done. (The option was shown before but had no effect; it works now.)
- Opening the door while a live view runs uses the live view's connection: it is immediate
  and the picture keeps running.
- The persistent notification after every successful unlock is gone; the lock entity showing
  "unlocked" for a few seconds is the confirmation.
- A frame type the integration does not know is skipped by its length instead of costing a
  resynchronisation every time it occurs (matters for station models other than the EVO 2).
- The station login uses the entry's stored client id instead of a new random one after
  every restart.

### Added

- Services `balter_evo2.start_live_view` (optional `duration`, `end_when_unwatched`),
  `balter_evo2.stop_live_view` and `balter_evo2.refresh_snapshot`, for example to go live
  when a doorbell automation fires.
- Camera attribute `still_taken`.
- [docs/PROTOCOL.md](docs/PROTOCOL.md): the wire protocol as far as it is known.

### Removed

- The option *Open the audio connection*. It never did anything.

### Upgrading

Update through HACS and restart Home Assistant. No reconfiguration is needed. The options
form of 1.0.0 stored its defaults whenever it was saved (a still refresh every 90 s, a 10 s
session hold); those two values are reset to the new defaults on upgrade, anything else you
chose is kept. To have periodic still refreshes again, set *Refresh the still image after*.
Dashboards keep working; see the README for cards.

## 1.0.0 (2026-11-24)

Initial version: config flow with the phone-app account, camera and door-opener lock over a
direct TCP connection to the station, `record_clip` service, diagnostics.
