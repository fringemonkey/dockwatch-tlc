# Dockwatch / TLC Save Manager
Windows x64 · 0.1.0 beta 10 · Unofficial community utility for The Last Caretaker

[Download Beta 10 for Windows x64](https://github.com/fringemonkey/dockwatch-tlc/releases/download/v0.1.0-beta.10/Dockwatch-TLC-0.1.0-beta10-win64.zip) | [Report a bug](https://github.com/fringemonkey/dockwatch-tlc/issues/new)

Dockwatch backs up your local saves after you close the game. You can name milestones, verify backups and recover a copy without overwriting your current game.

## New in Beta 10: lighter on slower PCs

- After a restart, Dockwatch no longer rewrites saves that haven't changed. It reads each save and its stored copy to confirm they match, and writes only what differs. **Back up now** and milestones work the same way.
- If Dockwatch started hidden, your snapshot list loads as soon as you open the window.
- Dockwatch reads each snapshot record once per session instead of every few minutes.
- The missing tray icon warning now clears when the icon comes back.

## Start with Windows

Suggested by a player. In Settings, check **Start with Windows, in the tray** and choose **Save settings**. Dockwatch then starts hidden when you sign in, waits about a minute, and backs up as usual. The first backup reads all your saves, so an older drive may be busy for a while. Click the shield to open it. This is off by default.

- Extract the ZIP to a folder you plan to keep first. To move Dockwatch or switch versions, choose **Exit** in the running copy, then run the new one once. Startup follows the last copy you ran from Beta 9 or later.
- If setup isn't finished or your settings can't be loaded, the window opens instead of hiding. Other problems, such as a missing backup drive, show as a tray notification.
- It applies only to your Windows account and needs no administrator rights. Turning it off in Task Manager works too.
- Before deleting Dockwatch, make sure the box is unchecked and choose **Save settings**, so no startup entry is left behind.
- If your settings can't be loaded at first, Dockwatch tries again every 20 seconds. The tray icon no longer tells Windows to hold up signing out.
- If Windows loses the tray icon, Dockwatch puts it back within about 30 seconds. If Windows still won't show it after about 30 more seconds, a hidden Dockwatch appears on the taskbar with a warning. Backups continue either way.

## An online copy, by code

If someone you know runs a Dockwatch server, they can give you your own code. Without one this stays off and Dockwatch never connects to the internet. The first server is small, private and invite-only, so there is nothing to sign up for.

1. Make your first backup with **Back up now**.
2. Choose **Online copy** and paste the code. Dockwatch suggests your three most recently changed save files. An autosave counts as one. Change them if you like, then save.

- After TLC closes, Dockwatch sends each chosen save that changed, at most once per day (UTC). Later changes that day go the next day Dockwatch runs. Saves over 48 MiB are not sent, and the first server takes three different saves a day.
- It runs in the background, so a slow connection does not hold up local backups. It stops if TLC starts. After a problem, Dockwatch warns you and tries that save again about an hour later, or when you click **Back up now**.
- The person running the server decides how long copies are kept. The first server keeps 14 days, and the newest copy of each save longer.
- **They can open your saves, which include your Steam ID.** The first server stores them on Cloudflare. Ask for your copies to be deleted if you want them gone.
- Your code works like a password. It is stored unencrypted in settings.json, so never share or attach that file. Use your own code, not a shared one.
- To get a save back, choose **Online copy**, **Show online copies**, then **Download selected**. Dockwatch checks that it downloaded intact and puts it in a new Recovery folder. It never installs a save.
- To turn this off, clear the code and save. That does not delete copies already online.

This is an extra copy. Keep your local backups.

## Fixed in Beta 8

- Starting TLC during a backup no longer shows an error. Dockwatch stops reading your saves, and automatic backups pick up again after you exit.
- On a full drive, the second copy no longer counts a snapshot with missing files as a good one when it removes older snapshots.

## A second copy in your cloud folder

If OneDrive, Google Drive, Box or another sync app already runs on your PC, Dockwatch can keep a second copy in its folder. This is off by default. In Settings, pick a detected folder or browse to one. Check the path if you have both a personal and a work account. Snapshots contain your Steam ID and account files, so avoid shared folders.

**Google Drive and Box are untested.** Copying into a OneDrive folder has been tested with disposable saves, but not the upload itself. If you try another service, verify a snapshot from the copy and [tell us how it went](https://github.com/fringemonkey/dockwatch-tlc/issues).

Dockwatch copies files into the folder. Your sync app does the uploading, and Dockwatch cannot tell if an upload finished. Check the sync app itself.

By default the copy holds the newest 10 snapshots plus every milestone. Change the number in Settings, or use 0 for everything. Rotation snapshots count toward the number, and the newest snapshot of your current saves is always included. Before removing an older snapshot from the second copy, Dockwatch checks that the local one is intact. If it is damaged, the second copy stays and you get a warning. Local snapshots are never removed. Turning the copy off or changing its folder leaves the old copy in place.

A full set of saves can exceed 100 MB, so check your cloud plan's free space. Files also take space on your PC unless your sync app keeps them online only. If a copy fails, Dockwatch warns you, keeps the local backup and tries again about five minutes later while TLC is closed, or when you click Back up now. When the drive is full, Dockwatch removes older snapshots from the copy only while it still holds the number you chose. Copying pauses when the folder's drive is low on space: below 7 GiB on the same drive as your archive, or 1 GiB on another drive.

Dockwatch checks each file as it copies it. After that it only checks that the files are there and the right size, about every 30 minutes, because reading them could download everything your sync app keeps online only.

To recover on another PC, download the whole folder at `Dockwatch\<PC name>\Dockwatch Backups` to a local drive. In Settings, choose the folder that contains Dockwatch Backups, then verify a snapshot. Keep the cloud copy, or a spare copy of the download, untouched: once you choose a folder, automatic backups of that PC's saves go into it too.

## Slots and appearance

Close any earlier Dockwatch instance before launching this build. Settings from before Beta 5 default to **System** and **Protect all slots**. In Settings, choose Light or Dark to override the Windows app theme.

To back up just file 0, uncheck **Protect all slots**, select only **File 0 / Slot 1** and save settings. This includes manual file 0, AutoSave_0 and their recognized rotations across all profiles. The numbers refer to filenames. An autosave can belong to a different world. Include file 0 if you want AutoSave_0, even when your manual save uses another number.

The selection applies to future automatic backups, manual backups and milestones. Shared account files, settings and unrecognized files remain included when a selected save is backed up. If no selected world is readable, Dockwatch warns you instead of claiming a successful live backup. Changing the selection leaves existing snapshots intact. A filtered recovery copy only contains the files that were captured. Never replace your whole save folder with a filtered copy.

## Before testing
Stop using Beta 1. Its reader can block save replacement on Windows. Automatic backups wait until TLC closes. Manual backups and milestones are refused while it runs, so make them after you exit. Leave the manager running after the game exits. No snapshots are taken during play, so overwrites within a session may be missed. Detection uses standard Voyage and The Last Caretaker process names. Unknown executables, starting TLC mid-copy or another writer such as Steam Cloud can still race a read. Wait for copying and sync to finish before launching. Tested on disposable saves.

## First run
1. Extract the ZIP to a folder without a percent sign (%) in its path. A name such as %USERNAME% can make the program relaunch itself endlessly. Run Dockwatch-TLC.exe as your regular Windows user. This beta is unsigned. SmartScreen or antivirus software may flag this single-file executable. Download it only from this GitHub repository and compare the ZIP with the SHA-256 on its release page. SHA256.txt inside the ZIP is for the extracted program. Leave protections enabled. No installation, administrator rights, Python or account required. No network connection is needed unless you turn on the online copy.
2. Confirm the Voyage SaveGames folder in Settings. The default is your Windows user folder followed by AppData\Local\Voyage\Saved\SaveGames. Browse if yours lives elsewhere. The manager also checks the adjacent SaveGameBackups folder if present.
3. Pick a local destination outside the game folders. Dockwatch creates a Dockwatch Backups folder there. Use a dedicated folder per Windows user. Keep an independent copy on another drive.
4. Close TLC and wait for Steam sync to finish. Click Back up now and then Verify snapshot. Check the profile path and slot timestamps. New milestone takes a named snapshot of the current saves.
5. Use Hide to tray while playing. Click the shield or choose Open Dockwatch from its menu. Exit or closing the window stops checks until you open Dockwatch again. Launch it yourself each session, or turn on **Start with Windows, in the tray** in Settings to have it start each time you sign in.

The first automatic snapshot needs two stable checks. Automatic polling runs about every 20 seconds. Fast overwrites can be missed. All profiles and account files in SaveGames are included, so treat archives as private. Unchanged files share storage. The default 20 GiB cap covers shared file data, excluding metadata and recovery copies. At the cap, unique new data pauses until you raise the limit or switch folders. A separate reserve keeps 5 GiB free. No automatic deletion from the archive. Keep the entire archive together. Changing locations leaves earlier archives in place. Browse to their parent folder to reopen them.

## Incomplete backups
An incomplete snapshot lists skipped files. Check the warnings and make a fresh backup after resolving them. A missing or unreadable snapshot record is skipped. Preserve the archive for investigation. When matching live data is available, the manager moves damaged objects to Quarantine and replaces them with verified copies. Quarantine and temporary working space are outside the data limit. The game rotation folder is backed up separately, including on manual captures. An empty rotation folder is normal.

## Recovery
Verify snapshot checks the stored bytes against SHA-256 hashes. It cannot tell if the game itself wrote a playable save. Stage snapshot opens a fresh, verified copy under Recovery. Stage selected slot copies just one world. Game rotations and individual slots can be incomplete. Snapshot dates are capture times. Check file timestamps and the Steam profile before using any copy.

The app never installs a save. For manual recovery, first close the game, independently copy the current save folder, and check Steam Cloud sync. Inspect the staged folder and match the correct account and slot. Do not blindly replace an account or a folder with a single file or a rotation. When in doubt, stop and keep both copies.

## Feedback and license
Send feedback through [GitHub Issues](https://github.com/fringemonkey/dockwatch-tlc/issues). The manager is MIT licensed. Bundled dependencies retain their own licenses.
Test with disposable saves first. Report the app version, Windows version, steps and exact error text. Redact usernames and Steam IDs. Do not post save archives. Settings live in %LOCALAPPDATA%\DockwatchTLC\settings.json. Do not attach that file, because it holds your online code if you have one. Start with Windows is a startup entry for your Windows account instead. There is no telemetry.

## Building from source
Use Python 3.12 x64 with Tk on Windows. Run these commands from this repository.

    python -m venv .venv
    .venv\Scripts\python -m pip install -r requirements.txt
    .venv\Scripts\python build_beta.py

The build runs the unit tests and the packaged --self-test on temporary saves. Output goes to dist. The tray uses pystray 0.19.5 (LGPL-3.0) from https://github.com/moses-palmer/pystray. To use a modified pystray, install it in the virtual environment and build again. Tcl terms are from https://github.com/tcltk/tcl/blob/core-8-6-branch/license.terms. See licenses in the ZIP.
