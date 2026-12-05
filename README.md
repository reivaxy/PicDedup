# PicDedup for Windows

Find **exact duplicate photos and videos**, choose which copies to keep, and move
the rest to the Windows Recycle Bin. Nothing is recycled without your confirmation.

## Features

- **Scan folders and subfolders** for identical file contents—not just similar-looking images.
- **Preview before choosing:** photo previews, static video thumbnails, and full file paths.
- **Keep control:** recycle one group or all unchecked copies across the list.
- **Track your progress:** ● marks groups ready to recycle; ✓ marks reviewed groups.
- **Adjust your workspace:** resizable panes and columns that scale with the window.
- **Common formats:** JPEG, PNG, HEIC/HEIF, WebP, AVIF, MP4, MOV, and more.

## Quick start

Launch the portable Windows app from its extracted app folder. In VS Code, use
**Terminal → Run Task → PicDedup: Run** instead.

### 1. Scan and review

Click **Choose folder…**, then **Scan media**. Select a group on the left and click
a file to preview it. **Open selected folder** opens its location in Explorer.

![Group review: preview a photo, compare folders, and choose copies to keep](docs/screenshots/review.png)

**Checked = keep. Unchecked = recycle after confirmation.** In this example, the
Camera copy is unchecked while the album and backup copies are kept.

When you first open a group, copies inside **Camera**, **DCIM**, **Pictures**, or
**Camera Roll** folders are automatically unchecked. At least one copy stays
checked. You can change every choice; unopened groups keep all copies checked.

Use **Previous / Next** to review more groups, or **Keep all / mark reviewed** to
keep a whole group. Your choices are remembered while navigating.

### 2. Confirm and recycle

- **Recycle unchecked copies…** applies only to the selected group.
- **Recycle all unchecked copies…** applies to your selections across the list,
  leaving unopened groups untouched.

![Recycle confirmation: inspect the full paths before choosing Yes or Cancel](docs/screenshots/confirm-recycle.png)

Check the visible file list before choosing **Yes**. **Show Details** also lists
kept paths; **Cancel** changes nothing.

*Screenshots use demonstration data, not personal files.*

## Safety notes

- At least one copy per group must remain. Files are rechecked before recycling;
  cleanup stops on errors and reports any copies already recycled.
- There is **no permanent-delete fallback**. Restore recycled files through the
  Windows Recycle Bin. Some network or removable drives may not support recycling.
- Keep backups and avoid moving or editing files during scanning or cleanup.
  Download cloud-only files first. Choices are not saved between app sessions.

## For developers

Requires Python 3.11+. Install with the `dev` extra in a virtual environment.
VS Code tasks: **PicDedup: Run**, **PicDedup: Tests**, and **PicDedup: Build Windows app**.
Distribute the **entire generated app folder**, not just the executable; users do
not need Python installed.
