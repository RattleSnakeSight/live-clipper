# Troubleshooting

## First checks

- `live-clipper doctor` checks Python, ffmpeg, ffprobe, the caption filters, the data folder, free disk space
  and the port. "Port 8765: in use" is only a problem if you registered that port as a redirect address.
- `live-clipper status` says whether the app is running, on which port, and its update state.
- `live-clipper logs` prints recent log lines (add `-f` to follow them). Secrets are masked in the logs.
- The Status page in the app shows the same, plus service states and the restart count.

## The browser says unauthorized

Open the app with `live-clipper start`. It opens the page with a fresh sign-in link.

## The page says Update pending or Can't check for updates

**Update pending** means a newer version is out. Live Clipper pauses its work until you update; your data
waits. Run `live-clipper update`. **Can't check for updates** means the check got no answer, for example
without internet; the app retries by itself. Both are explained on [Updating](updating.md).

## `live-clipper` is not found

The folder pipx installs programs into is not on your PATH yet. Run `python -m pipx ensurepath`, open a new
terminal, and try again. Meanwhile `python -m live_clipper start` works too.

## The app keeps restarting

Check `live-clipper logs` and the restart list on the Status page, then run `live-clipper doctor`.

## Startup or shutdown cannot verify the running instance

If startup says the instance owns its lock but is not responding, check `live-clipper logs` and try
`live-clipper stop`. If stopping times out, it reports failure and keeps the lock. Update and uninstall also
stop at that point. The command never kills another program just because its process ID or name looks right.

An older installation may have a PID-only lock. If the new copy cannot verify that older instance, stop it
using its original installation first, then retry. Do not delete lock files while an instance might still run.
For the new lock format, the operating system releases ownership after a crash; a leftover record does not
prevent a later start. Start-at-login still requires signing in, and nothing records while the computer sleeps.

If startup reports a surviving worker without its supervisor, use `live-clipper stop`, then start again.
The worker keeps its own lock until it exits, so another worker cannot use the same data folder in the meantime.
If that worker cannot respond to stop, restarting the computer releases its OS locks. Start again after signing in.

## A console flashes when I sign in to Windows

Run `live-clipper service repair` to check the existing Windows login task without changing it. If the
check finds an older task that launches `python.exe`, run `live-clipper service repair --apply` to switch
to the windowless launcher. This keeps the login schedule and checks the result without starting the app.
Use the installation that created the task. If you set a custom data folder, include the same
`--home <folder>` before `service` in both commands.

The repair skips disabled tasks and refuses tasks it cannot verify. Avoid editing the task in Task
Scheduler during repair. Live Clipper blocks overlapping changes from its own commands, but other
programs can still edit the task. If verification fails, the change may already have taken effect.
Inspect the Live Clipper task in Task Scheduler before trying again.

## ffmpeg or ffprobe is missing

`doctor` says "not found: install ffmpeg". Install it and run `doctor` again:

- Windows: `winget install Gyan.FFmpeg`
- macOS: `brew install ffmpeg-full`, then add `export PATH="$(brew --prefix ffmpeg-full)/bin:$PATH"` to
  `~/.zprofile`
- Linux: `sudo apt install ffmpeg`

If `doctor` says the caption filters are missing, your FFmpeg build lacks libass or freetype. Install one of
the builds above; on macOS the plain `ffmpeg` formula is not enough.

Open a new terminal afterwards so the new program is found. If it is installed but not on your path, you can
point the app at it with the ffmpeg path setting.

## The port is busy

Live Clipper prefers port 8765. If something else uses it, `live-clipper start` picks another free port and
prints the address. That is fine, but a redirect address you registered with Kick or another platform includes
the port, so register the new one shown in the app. To free the usual port, close the other program.

## The disk is full or recording paused

Live Clipper stops starting new clips when free space is low or when it has used the disk cap you set. If
space gets critically low, recordings pause and resume once there is room. It cleans up in this order:

1. Temporary render files older than an hour.
2. Trash past its keep time (one week).
3. Posted clips older than your retention period move to trash. The period counts from a clip's last
   successful post, on any platform. The post itself stays. If you ticked "Delete for good at once", they are
   deleted instead and the trash is emptied.
4. If you ticked that cleanup: clips that were never posted, 24 hours after they were made.
   With "delete the oldest at the cap" ticked, clips that only the selection rules rejected (no decision of
   yours, never sent anywhere) are deleted oldest first as the cap comes near, so about 2 GB stays free for
   live recordings. Their history stays, and they are not marked as rejected by you.
5. If space is still short, trash is emptied early, then original recordings of posted clips (or whole
   posted clips first, depending on your answer), oldest first.

Unless you tick the cleanup in step 4, clips that are not posted yet are never deleted automatically. A clip
that is waiting to be posted, held for your Post click or still being uploaded is always kept. A clip sent
only to the test destination counts as not posted, because nothing was posted anywhere. If the cap is full of
unposted clips, post or reject some, tick that cleanup, or raise the cap. The Status page lists what would be
cleaned next.

When a connected sender for Instagram and TikTok reports that a platform refused a post for its daily limit and
will try once more, the clip's finished video stays until a day after that platform's waiting time ends, even
past the retention period. Its original recording may still go. These videos share a reserve of 2 GB at most
inside your cap (the newest waiting times first); the storage view shows how much it holds.

You can also free space yourself. **Reject** on a clip deletes its video files at once. **Clean up now** in
Settings runs your cleanup rules at once: it deletes every rejected clip, every posted clip whose keep time is
over, and old trash and temporary files. It never deletes a posted clip that is still inside the keep time you
set. If "delete posted clips after the keep time" is not ticked, there is no keep time and it deletes every
fully posted clip. **Preview cleanup** shows the same list with the bytes first: posted clips,
rejected clips, clips that were never posted, other items, and what is kept. Kept: posted clips inside their
keep time, and clips that are waiting, approved, being posted, shared by another clip, or not decided yet.
Under the storage figures, Settings also says when the automatic cleanup last looked, when files were last
removed and when the next clip's time is up.

A clip folder that holds a file Live Clipper did not put there is never deleted, by a rule, by Clean up now
or by Reject: the file may be yours. The preview names the clip and the file. Move the file out of the folder
and the cleanup carries on.

A clip whose files were removed stays on record with the state **Files removed**, so the app still knows
where it was posted and does not post it twice. It leaves the library and the dashboard for good. A link to
its page still opens and shows where it was posted; it can no longer be played, changed or posted. A clip that a separate sender program (such
as the Metricool sender) may still post is kept until its retention period ends, and the preview names it with
the reason. So is a clip the sender took when no receipt of the sender shows the post public: its outcome is
unknown, so it is kept for the retention period from the time the sender took it, and only then follows the
rule for clips that were never posted. Nothing is posted or re-posted by cleaning up, and the record of what was sent stays.

Clean up now deletes only what its confirmation listed. Anything that changed after that list was made, or
that started being posted or became shared meanwhile, is left in place. Anything that became removable
meanwhile is left for next time. The message afterwards says how much was freed, what was left and why. A
confirmation works once and only for about ten minutes, and not after the app restarts. If it says the list is
too old or no longer known, press Clean up now again to see a fresh list.

## Platform problems

Look at the message on the channel's dashboard row or the delivery line first. It names the cause and the
fix. Setup steps for each platform are on [Platforms](platforms.md) and [Posting](posting.md).

| Message or sign | Cause | What to do |
|---|---|---|
| A destination needs a reconnect, or a delivery says Paused | The sign-in expired or was revoked. On YouTube this happens every 7 days while your Google consent screen is in Testing, and when you change your password or remove access. Instagram tokens last 60 days and cannot be refreshed once expired. | Click Connect again (or paste a new Instagram token). Waiting clips continue. |
| A Twitch, Kick or YouTube channel says needs action, credentials rejected | Wrong or expired client ID, secret, key or token. | Fix them on the Sources page, or sign in again. |
| "rate limit" or "too many requests" | The platform said slow down. | Nothing. The app waits for the time given and tries again. |
| YouTube "quota exceeded" | The daily quota is used up (it resets at midnight Pacific time). Chat reading uses a lot of it. | Wait, turn off YouTube chat, or watch fewer channels. |
| YouTube upload limit | 100 uploads a day per project. | Wait for the next day. |
| TikTok posts are private or only drafts | Your app is not audited, or inbox mode is on. | See [Posting](posting.md). Finish drafts in the TikTok app. |
| TikTok `unaudited_client_can_only_post_to_private_accounts` | Unaudited apps can only post privately. | Make the account private, or use drafts. |
| Instagram upload says it needs a public address | Instagram Login cannot take local files. | Set the public video folder address, or use Facebook Login. |
| A YouTube upload is private | The destination's privacy setting, or a rule on Google's side. | Check the destination's settings and YouTube Studio. |
| YouTube "Sign in to confirm you're not a bot" when recording | YouTube refuses playback to this computer's network. | Use a feed address from the creator, or run the app from a network YouTube accepts. |
| Channel stays "waiting" with YouTube | The app searches YouTube rarely to save quota, so it can notice a stream late. | Wait up to 15 minutes, or use a feed address. |
| Kick chat unavailable | Kick sends chat only to a public https address. | Set one, or leave chat off. |
| A delivery says Check the account | The app cannot tell whether an upload landed. | Check the account, then press "Confirm posted" or "Confirm not posted" on the clip's page. |
| No clips appear | The channel is not live, a gated channel's title does not match the format, or no moment passed the format's checks yet. | Check the channel's state on the Dashboard, and see [Monitoring](monitoring.md). |
| Nothing records overnight | The computer slept or was turned off. | See "Keep the computer on" on [Monitoring](monitoring.md). |

## Webhook notifications do not arrive

Check the address in Settings. A failed webhook is logged as a warning and does not stop the app. Browser
notifications only show while the app is open in a tab.

## Still stuck

Run `live-clipper logs`, find the first line with ERROR or warning, and read it. Do not post logs publicly
without reading them first, even though secrets are masked.
