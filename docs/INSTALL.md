# Installing MX5-flex, step by step

This guide uses the **MX5-flex app** for Mac and Windows. It runs Flex Prime 5.2 (5.2.0) on your
HeadRush MX5, and you can go back to the original firmware at any time.

> **Unofficial, and at your own risk.** MX5-flex is not made or supported by HeadRush or
> inMusic. Please don't ask HeadRush for help with it;
> [open an issue here](https://github.com/japes98/mx5-flex/issues) instead.
> **MX5 only:** don't use it on a Gigboard, Pedalboard or any other HeadRush pedal.

<!-- Screenshots: Before adding one,
     crop or blur anything personal (other files in Downloads, your user name in paths) and strip
     its metadata. -->

**Contents**

1. [What you need](#1-what-you-need)
2. [Get the app](#2-get-the-app)
3. [Get the two HeadRush updaters](#3-get-the-two-headrush-updaters)
4. [Install Flex Prime](#4-install-flex-prime)
5. [After the install](#5-after-the-install)
6. [Going back to the original firmware](#6-going-back-to-the-original-firmware)
7. [The hardware test](#7-the-hardware-test)
8. [If something goes wrong](#8-if-something-goes-wrong)

---

## 1. What you need

- **Your MX5, freshly updated with HeadRush's own MX5 2.7 Firmware Updater.** Run it first,
  even if you think your MX5 is already on 2.7. This puts your MX5 in the exact state MX5-flex
  was tested from. It keeps your rigs and settings.
- The MX5's **power supply** and a **USB cable**.
- A **Mac** (Apple Silicon or Intel) or a **Windows PC** (64-bit), with about **7 GB of free
  disk space**. The app needs it for a short time while it builds the firmware.
- Plug the MX5 **straight into the computer**, not into a hub or dock. On a laptop, turn off
  **Low Power Mode** (Mac) or **battery saver** (Windows): the install is much slower with it on.
- About **15 minutes on a Mac**. On Windows, allow **30 to 60 minutes**: building the firmware
  is much slower there (see step 3).

You don't need to know any commands. The app does the work and tells you exactly what to do with
the pedal.

## 2. Get the app

**[Download the MX5-flex app](https://github.com/japes98/mx5-flex/releases)** from the newest
release at the top of that page. Under **Assets**, choose the file for your computer:

| Your computer | File to download |
|---|---|
| Mac with Apple Silicon (M1, M2, M3, M4…) | `MX5-flex_…_aarch64.dmg` |
| Mac with an Intel processor | `MX5-flex_…_x64.dmg` |
| Windows PC (64-bit) | `MX5-flex_…_x64-setup.exe` |

Not sure which Mac you have? Apple menu → **About This Mac**: it says **Chip: Apple M…** or
**Processor: Intel**.

### On a Mac

1. Open the downloaded `.dmg` and drag **MX5-flex** onto **Applications**.

   ![Drag MX5-flex onto Applications](images/mac-00-drag-to-applications.png)

2. Open **MX5-flex** from Applications. The first time, macOS says it can't check the app and
   won't open it. That's expected: the app isn't from the App Store and isn't signed with a
   paid Apple developer account. Click **Done**.

   <img src="images/mac-01-not-opened.png" alt="macOS: MX5-flex Not Opened" width="300">

3. Open **System Settings → Privacy & Security**. Scroll down to **"MX5-flex" was blocked to
   protect your Mac** and click **Open Anyway**.

   <img src="images/mac-02-open-anyway.png" alt="Privacy &amp; Security: Open Anyway" width="600">

4. Confirm with Touch ID or your password.

   <img src="images/mac-03-password.png" alt="Confirm with Touch ID or your password" width="300">

5. macOS asks one last time. Click **Open Anyway**. From now on, MX5-flex opens normally.

   <img src="images/mac-04-open-anyway-confirm.png" alt="Open MX5-flex? Open Anyway" width="300">

### On Windows

1. Run the downloaded installer (`MX5-flex_…_x64-setup.exe`).
2. Windows may show **"Windows protected your PC"**. That's expected: the installer isn't signed
   with a paid certificate. Click **More info**:

   <img src="images/win-01-smartscreen.png" alt="Windows protected your PC: click More info" width="400">

   then **Run anyway**:

   <img src="images/win-02-run-anyway.png" alt="Windows protected your PC: Run anyway" width="400">

3. Follow the installer (**Next**, **Install**, **Finish**). It opens MX5-flex at the end; later,
   open it from the Start menu or the desktop shortcut.

   <img src="images/win-03-setup.png" alt="MX5-flex Setup" width="400">

## 3. Get the two HeadRush updaters

MX5-flex doesn't include any HeadRush firmware. It builds the firmware on your computer from
HeadRush's own updaters, which you download from HeadRush.

1. Go to **[headrushfx.com/downloads](https://www.headrushfx.com/downloads)**. The app has a link
   to that page too.
2. Download these two updaters. For each, the Mac or the Windows version works, on any computer:

   | Updater | Mac version | Windows version |
   |---|---|---|
   | **Flex Prime 5.2** (the file says 5.2.0) | `HeadRush Flex Prime 5.2.0 Firmware Updater - Mac.zip` | `HeadRush Flex Prime 5.2.0 Firmware Updater - Win.exe` (or `.exe.zip`) |
   | **MX5 2.7** | `HeadRush MX5 2.7 Firmware Updater - Mac.zip` | `HeadRush MX5 2.7 Firmware Updater - Win.exe.zip` (or `.exe`) |

   Those are the exact file names. Other versions won't work: the app checks each file and says
   which version it found. The app only reads these files and never runs them.
3. Leave them in your Downloads folder.

**On a Mac, Safari may unzip the downloads for you,** so you'll have
`HeadRush MX5 2.7 Firmware Updater.app` instead of a `.zip`. That's fine: the app accepts both.

## 4. Install Flex Prime

Open MX5-flex and click **Upgrade**.

<img src="images/app-01-start.png" alt="Start screen" width="700">

### Before you start: run HeadRush's own updater

First, run HeadRush's own MX5 2.7 Firmware Updater on your MX5, even if you think it's already
on 2.7. This puts your MX5 in the exact state MX5-flex was tested from. It keeps your rigs and
settings.

The app then asks: **"Did HeadRush's updater finish, and did your MX5 start normally
afterwards?"** If it did, click **Yes**. If not, click **No**, get your MX5 working with
HeadRush's updater first, then come back.

<img src="images/app-02-firmware-27.png" alt="Before you start: run HeadRush's own updater" width="700">

### Step 1 of 4: your HeadRush updaters

Drag in one of the two updaters, or click **Choose file…** and pick it. Then do the same for the
other one. Either order works. The app checks each one and shows its version:
**MX5 2.7 – OK** and **Flex Prime 5.2.0 – OK** (HeadRush's page lists this one as "5.2").

<img src="images/app-03-updaters.png" alt="Both updaters checked" width="700">

If it says the file isn't a HeadRush updater, or the wrong version, check that you downloaded
the two named above.

### Step 2 of 4: storage and backup

Flex Prime keeps its own files (NAM captures, IRs, songs) in a drive of its own. This step
decides where that drive lives, and backs up your MX5's files first. Neither place changes your
MX5's own files.

| Place | What it is | Size |
|---|---|---|
| **Alongside** | Next to the MX5's own drive, on the internal storage. The MX5 makes it at Flex Prime's first start. Nothing to do now. | 48 to 256 MB, whatever is free there. The computer can't see that space; the [hardware test](#7-the-hardware-test) tells you exactly, and the app remembers its answer. |
| **Inside** | One hidden file, `FLEX/FLEX.IMG`, in the empty space of the MX5's own drive. The app makes it now, over the MX5's USB Transfer. | You choose: up to what is empty in the MX5's own drive, less 200 MB that always stays free for the MX5. On older MX5s the drive's space is only partly reserved and Inside uses real free space on the MX5's internal storage: the app then offers less, so that 600 MB stay free there. The hardware test says which case your MX5 is and gives the app the exact number; without one the app assumes the older case. |

1. Start the MX5 normally (the original firmware), connect USB and open **USB Transfer**.
2. Click **Continue**. The app finds the MX5's drive by itself and shows how full it is and what
   Flex Prime would get in each place, with a recommendation: Alongside when it is known to give
   256 MB, otherwise Inside.
   - **Skip, install Alongside** leaves this step out. It also skips the backup, and says so.
3. **Back up (recommended)**: the app copies your MX5's files to a folder on your computer and
   checks the number of files, the sizes and every checksum. On a Mac and on Linux it reads the
   drive from a read-only mount. Windows can't do that without administrator rights, so there
   the app only reads.
4. Choose the place. For **Inside**, choose the size (the suggested one is first). The app writes
   the file and shows the time left; the first seconds show how fast your connection is.
5. The app **ejects the drive itself** and says when that is done. **Wait for that** before you
   touch the MX5 or the cable. Then tap **Sync** on the MX5, wait until it finishes, click
   **synced**, and turn the MX5 off.

**If the cable is pulled before the eject has finished**, the MX5's drive is left marked "not
closed properly" and the Flex drive file may be incomplete. Flex Prime never uses a Flex drive
it can't fully trust: at its start it says why on the MX5's screen and uses a drive Alongside
instead. To fix it, tap Sync (the original firmware then checks its drive) and do this step
again before you install. If Flex Prime is already installed: Revert, then Upgrade again.

**What the computer leaves on the MX5's drive.** Apart from the hidden `FLEX` folder: on a Mac
and on Linux, nothing (the app removes the hidden folders macOS adds to every drive it opens).
On Windows the hidden folder `System Volume Information` may stay; Windows does not let an app
remove it, and the MX5 ignores it.

**Changing the place on a later install.** Nothing is moved for you, and the old drive stays
where it is with its files. From Inside to Alongside, the app renames the file to
`FLEX/FLEX.OLD` so Flex Prime stops using it; you can switch back later. To take your files
across: in Flex Prime, connect USB and copy them to your computer before you switch, and copy
them back after the install.

### Step 3 of 4: building your firmware

The app builds the firmware from the two updaters, then checks it, file by file, against a
second copy it builds from scratch. You don't need to do anything.

**How long this takes depends a lot on your computer:**

| Computer | Building + checking |
|---|---|
| Mac with Apple Silicon | about 2 minutes |
| Windows on a recent PC | about 30 minutes |
| Windows on an older PC (10+ years) | about 50 minutes |

On Windows it's much slower than on a Mac, mainly because Windows checks every file the app
writes. The progress bar keeps moving and the timer keeps counting while it works. Leave it
running, and don't let the computer go to sleep.

<img src="images/app-05-building.png" alt="Building and checking" width="700">

If you've built the firmware before, the app first checks the one it already has (a few
seconds). If it's identical to the known-good firmware, it asks whether to **use** it or
**rebuild**. Either is fine; **use** saves the build and the check.

### Step 4 of 4: install

1. **Unplug USB** and **turn the MX5 off**.
2. **Hold footswitches 1 and 2** while you turn it back on. Keep holding until you see the
   **update screen**.

   <img src="images/mx5-update-screen.jpg" alt="The MX5's update screen" width="500">

   The update screen is the red **MX5** logo with an **UPDATE** tab at the bottom.

3. **Plug USB** into your computer. The app says **Waiting for your MX5 … found.**
4. Type **FLASH** and click **FLASH**. This is the only step that changes your MX5.

<img src="images/app-06-flash.png" alt="Type FLASH to install" width="700">

The install takes about a minute. **Don't unplug or turn off the MX5 until the app says it's
finished.** During the write, the app won't let you stop or quit, so a stray click can't
interrupt it.

<img src="images/app-07-finished.png" alt="Finished" width="700">

When it says **Finished!**, click **Finish**. Your MX5 restarts into Flex Prime. The first start
takes longer than later ones (a minute or two on the MX5 logo), because Flex Prime sets up its
own USB drive and copies its factory presets and impulse responses onto it.

## 5. After the install

- **Flex Prime's USB drive may be smaller than 256 MB.** HeadRush's original firmware reserves
  about 2.6 GB of the MX5's 3 GB internal storage for its own USB drive, and MX5-flex never
  touches that (the original firmware needs it again after a Revert). Flex Prime gets what is
  left: a USB drive of up to 256 MB, smaller on an MX5 with little free storage. That's still
  room for plenty of NAM models and impulse responses. The hardware test tells you the size
  in advance (see [The hardware test](#7-the-hardware-test)).
- If the MX5 asks about **loading your last saved state**, either answer is fine.
- To add **NAM models, songs, drum kits and impulse responses**, see
  [Adding your own sounds](../README.md#adding-your-own-sounds).
- Some Flex Prime features need hardware the MX5 doesn't have (Wi-Fi, for example). See
  [What's different from a real Flex Prime](../README.md#whats-different-from-a-real-flex-prime).

## 6. Going back to the original firmware

Open MX5-flex and click **Revert**. You only need the **MX5 2.7 Firmware Updater** this time.

1. Drag it in or choose it. The app checks it (**MX5 2.7 – OK**).
2. Put the MX5 in update mode exactly as before: USB out, power off, hold footswitches **1 and 2**
   while you turn it on until you see the update screen, then USB in.
3. Type **FLASH**. The restore takes under a minute.

<img src="images/app-08-revert-finished.png" alt="Restore finished" width="700">

The MX5 restarts with the original HeadRush firmware. Your rigs, presets and saved content should
be just as you left them. If anything is missing, copy it back from your backup with USB Transfer
(see [Putting your backup back](../README.md#putting-your-backup-back)).

If Flex Prime's drive was **Inside** the MX5's own drive, the hidden `FLEX` folder is still
there and still takes its space. At the end of a Revert the app offers to look for it: start
the MX5, open USB Transfer, and choose **Keep it** (for a later install) or **Delete the FLEX
folder**. The app ejects the drive afterwards; then tap **Sync**.

To install Flex Prime again later, click **Upgrade**.

## 7. The hardware test

The hardware test checks your MX5 without installing Flex Prime for good. Use it if Flex Prime
didn't start on your MX5, or if you'd like to check your MX5 first. It takes about 10 minutes.

Open MX5-flex and click **Install the hardware test** (the link below the two buttons). Put the
MX5 in update mode as for an install, and confirm with the word **TEST**.

> Install Hardware Test: this temporarily replaces your MX5's firmware with a test system.
> For about 10 minutes your MX5 can't be used as a pedal and stays on its loading screen;
> that's expected. When the test finishes, you choose: go back to the original firmware
> (about a minute), or install Flex Prime if every part passed. Your rigs, presets and
> settings are not changed.

The test system checks the screen, graphics, sound and controls, the free internal storage,
and reads the log of your earlier Flex Prime starts.

When the report is in, the app shows the results, including a line such as
**Space for Flex Prime: OK (USB drive 152 MB…)**. Then you choose:

- **Install Flex Prime** (only offered when every part passed),
- **go back to the original firmware** (about a minute), or
- **Save report to share**: one file with the report and the app's log, with your user name and
  any serial numbers removed. Attach it if you [open an issue](https://github.com/japes98/mx5-flex/issues).

**What you may see during the test:**

| What you see | What to do |
|---|---|
| Mac: **"Allow accessory to connect?"** | Click **Allow**. Without it, the Mac can't see the report. |
| Mac: **"The disk you attached was not readable"** | Click **Ignore**. |
| Windows: **"Do you want to allow this app to make changes to your device?"** | Click **Yes**. The app only reads the report. |
| Windows: **"You need to format the disk"**, or extra drives appearing | Click **Cancel** and ignore them. **Never format.** |
| **"No report came back"**, but a drive named **MX5REPORT** appeared | Copy **REPORT.TXT** from that drive and attach it to an issue. |

## 8. If something goes wrong

**Everything you need to know is on the screen.** Every message also saves a log; click
**Show log file** to find it, and attach it if you [open an issue](https://github.com/japes98/mx5-flex/issues).

| What you see | What to do |
|---|---|
| "There isn't enough free space … to build the firmware" | Free up the amount it names (empty the Trash or Recycle Bin too), then click **Upgrade** again. |
| "I couldn't find that installer" | Drag the file in again, or use **Choose file…**. |
| "Waiting for your MX5 …" doesn't find it | Check the MX5 shows the **update screen** (footswitches 1 and 2 at power-on), try another USB cable or port, and plug straight into the computer rather than a hub. |
| "Did HeadRush's updater finish, and did your MX5 start normally afterwards?" and it didn't | Get your MX5 working with HeadRush's own MX5 2.7 Firmware Updater first. |
| After an install the MX5 stays on the MX5 logo for more than 5 minutes | Older versions of MX5-flex did this on MX5s with little free internal storage; the current one fixes it. If you used an older version, simply **Upgrade** again with the current one. If it still happens, put the MX5 in update mode and run [the hardware test](#7-the-hardware-test), then save the report and attach it to an issue. |
| The MX5 shows **"Not enough free internal storage for Flex Prime"** | There is too little room even for a small Flex Prime USB drive. Run [the hardware test](#7-the-hardware-test) and attach the report to an issue, or **Revert** to the original firmware. |
| A message about the USB connection (libusb) or a part of the app | Download the app again and reinstall it. If it happens again, open an issue with the message. |
| The install stopped partway (power cut, cable pulled) | The MX5's startup chip is never written, so update mode still works. Put it in update mode and run **Upgrade** or **Revert** again. |

Nothing on your MX5 changes until you type **FLASH**, so you can stop and start again at any
point before that.
