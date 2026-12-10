# Editing

Open any clip to trim it, change the framing, fix captions and re-render. Edits apply to that clip only.
The original recording stays until storage cleanup removes it (see [Troubleshooting](troubleshooting.md) for the cleanup order),
so you can keep re-editing a clip while its original is still around.

## What you can change

- Trim. Set a new start and end, in seconds from the start of the clip. You can trim only within the clip's
  length limit (60 seconds in the default preset).
- Title. The hook text shown at the start of the clip. It is stored per language (English and Spanish).
- Captions. Correct the text of the burned-in captions, per language.
- Framing. Auto, fit, crop, split or stack.
- Preset. Switch the whole look to another preset for this clip only.
- Look of this clip only. Video quality (CRF), video height, caption size, caption position and whether the
  title shows. These replace the preset for this clip alone. The form starts from the clip's current values and
  only the values you change are sent. Each field explains itself.

Then click Render again. The app makes a new video from the original recording with your changes. A clip
whose original is gone (expired or discarded) can no longer be edited.

## Subtitles to check before posting

Subtitles show each word when it is said. Speech recognition sometimes hears a short phrase again and again
with squeezed timing, which may mean some of those words were never said. The app then listens to that part
again; when it still cannot tell, the clip is held and is not posted by any route until you check it.

On a vertical post, subtitles stay inside the part of the picture that TikTok, Reels and Shorts leave free of
their own buttons, captions and hashtags. After each finished video the app draws its subtitles to check this;
a phrase that still does not fit (for example one very long word) holds the clip the same way. Shorten it in
the captions and save.

- The bell at the top right shows how many clips wait for a check. Opening it, or opening a clip, changes
  nothing.
- On the clip page, play the clip around the moments listed under "Subtitles to check before posting". If a
  word is wrong or repeated, correct it in the captions and save; that makes a new video, which you then check.
- When the subtitles are right, press "Mark subtitles as checked". The check covers the version you looked at:
  if the clip changed in the meantime, look at it again.
- After the check the clip follows the usual posting rules. With Automatic posting it can be posted; anything
  already waiting for you still needs Post.

## Automatic framing

For gaming clips with the streamer's camera in a corner, automatic framing puts the camera on top and the game
filling the rest of the picture. The clip page shows what the finished video (the one posting sends) uses, and
can make an optional private comparison preview: click "Make private preview" (or "Make private full-size
version"). The app finds the streamer's face and the edges of the camera in the clip itself, keeps the game
crop clear of the camera, and lists what it decided and anything it was unsure about.

- The preview itself is a private file and is never posted. The panel says which layout the posted video
  uses.
- When the camera cannot be found, moves during the clip or looks unusual, the preview keeps the whole frame
  and says the clip needs a person to look. Nothing is hidden on a guess.
- A preview goes out of date when the clip changes (trim, captions, title or preset); make it again.
- The files stay in the clip's own folder and are removed with the clip by storage cleanup.
- A preset can make a private preview for every new clip: turn on "Make private framing previews
  automatically" under Automatic framing in the preset. It is off by default.
- "Headline duration in framed videos (seconds)" sets how long the headline shows in framed videos, 5 seconds
  by default. Turning the title off in the preset turns it off here too.

### Using automatic framing for posted gaming clips

Turn on "Use automatic framing for gaming posts" under Automatic framing in a preset to let the posted video
of new gaming clips use automatic framing. It is off by default and applies only when all of these hold:

- the clip was cut after the switch was turned on (older clips keep their layout);
- the gameplay check found the game on screen in this clip. That check looks for the game of the selection
  format, so a game needs a matching format first. Fortnite, Marvel Rivals, Rainbow Six Siege and League of
  Legends have optional built-in formats: pick one for a channel on the Channels page. Clips of other games keep
  the standard layout;
- the camera was found with confidence. When it was not, or the analysis failed, the clip keeps the standard
  layout and the clip page says why.

The decision is made before the clip's first finished video, so nothing is posted in another layout first,
and every language version of the clip uses the same framing. Choosing another framing in "Change this clip"
replaces it for that clip. The posting rules stay as they are: the gameplay check, the two hours between a
streamer's posts and one post per moment on each account.

### A camera the app cannot find

Some streams show something the app cannot recognise as the streamer's camera, for example an animated avatar
(a VTuber) instead of a webcam. The app does not guess: a gaming clip whose camera was not found, or whose
guessed camera floats inside the game picture (often a character portrait of the game), waits for you. To frame
such a channel the same way every time, pin the camera area in a preset:

1. Duplicate a preset. Under Layout choose Split and enter the camera area as left, top, width and height, each
   from 0 to 1. Make it a little larger than the avatar so its movements stay inside.
2. Use that preset for the channel: as the preset of a format picked for the channel on the Channels page, or
   in a rule limited to that streamer.

The top panel shows the whole area: when its shape differs from the panel's, the app widens the view around it
(a little of the game beside the avatar) instead of cutting off its head or feet. The headline then sits just
below the camera panel, not over the avatar.

A pinned split is used as it is for every new clip and does not wait for review. Auto with a camera area is
different: the app then checks in each clip that a real face (or a bordered, live camera picture) is inside
the area, which a drawn avatar on top of the game usually does not pass, so such a clip keeps the whole frame
and waits.

A pinned split trusts the area even when the avatar is not there: a pause screen, a scene change or another
game layout would put something else in the top panel. To guard against that, give the preset a reference
picture of the avatar:

1. Pick a finished clip of that channel in which the avatar is inside the pinned area the whole time.
2. With the app running, send `POST /api/presets/<preset id>/presence` with `{"clip_id": <clip number>}` (the
   API page lists it; your agent can do it for you). Add `"at": [seconds, ...]` to use only those moments of
   the clip. The app refuses a clip where the avatar is missing for a while.

From then on the app looks for the avatar in a few moments of each clip before it renders the split. When it
is not seen in most of them, the clip waits for you with the reason "the pinned camera's avatar was not seen
in this clip". Choosing a layout on the clip's page renders it as you chose, without the check. Take the
reference again after the avatar changes its look or the camera area changes; remove the Presence entry from
the preset's layout to stop the check.

When a gaming clip of such a channel still finishes without a confirmed camera split (for example a clip cut
before the reference was taken, or one checked by an older version of the check), the app renders it once
more by itself with the preset's pinned split, and the avatar check decides. If it passes, the clip goes on to
posting as usual; only posts that were waiting for the layout and were never sent go out, with the new video.
If it fails, the clip waits for you with the reason "automatic repair could not confirm the camera". This
happens once per video, only when the channel has no layout of its own, and never for a clip whose layout you
picked.

## Rules of the editor

- A clip can be edited when it is ready (the preview or final video exists). A clip still being cut cannot.
- One edit or render runs at a time per clip. If you start a second, the app says one is already running.
- If you ask for a render with nothing to change, the app tells you so.
- Captions in a language must be finished before you render that language.

## The manual review queue

In manual posting mode every finished clip waits in the review queue ("Waiting for your approval" on the
Clips page). In automatic mode only clips held by a rule or by the gameplay check wait there. For each clip:

1. Watch the preview.
2. Edit it if you want, and render again.
3. Click "Post to" and the destination, or Reject the clip (or Cancel its delivery) if you do not want it.
   Reject also deletes the clip's video files from this computer and frees that space; it cannot be undone.
   The files stay only while an upload of the clip may still need them, another clip shares them, or the clip is
   being cut or rendered, and the clip page says so. The record of what was sent is always kept.
   If Reject kept the files because a render was running, wait for that render to finish, then use
   Settings > Clean up now: the preview lists the rejected clip, and confirming it removes the files.

Nothing is posted until you click Post. A clip that is held for review by a rule shows up in the same queue.
Clips in the queue are never removed by storage cleanup. Clicking "Clean up now" in Settings deletes, at once,
fully posted clips and rejected clips, and only those its confirmation listed; approved clips, clips in the queue and clips still being posted stay. A clip that is being
cut or rendered keeps its files, its original and its temporary files, by Clean up now and by automatic cleanup,
even when the render starts after the preview; it is listed again once the render finishes. How posting and its states work is on
[Posting](posting.md).
