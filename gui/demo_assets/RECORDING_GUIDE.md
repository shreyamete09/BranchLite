# BranchLite Tutorial Video Recording Guide

This folder stores the media assets for the `/demo` guided tutorial screen.

## Expected Files

- `gui/demo_assets/tutorial.vtt` — Synchronized English WebVTT captions (already created).
- `gui/demo_assets/tutorial.mp4` — Your real screen recording of BranchLite (~6 minutes 15 seconds). Optional WebM fallback: `tutorial.webm`.

> **Note:** Until `tutorial.mp4` is added here, `/demo` automatically shows an honest **"Screen Recording Pending"** placeholder with clickable chapter previews and direct access to **Start Practicing**.

## How to Record the Tutorial Video (Step-by-Step)

1. Start BranchLite locally:
   ```powershell
   .\run_gui.bat
   ```
   Open `http://127.0.0.1:5000/demo` and click **Start Practicing**.
2. Open a screen recorder such as **OBS Studio** (free), **Windows Snipping Tool (Video)**, or **Xbox Game Bar (`Win + Alt + R`)**.
3. Record at **1920×1080** or **1280×720** MP4 (H.264 / AAC) following the 8 chapters in `tutorial.vtt`:
   - `0:00 – 0:40` **Welcome & Overview**: Show the sample C++ project (`README.md`, `main.cpp`, `student.h`, `student.cpp`, `notes.txt`).
   - `0:40 – 1:25` **Initialize Repository**: Click **Initialize Repository** (`branchlite init`) and point out `branch: main`.
   - `1:25 – 2:10` **Add & Stage Files**: Edit `student.cpp` (`score_ >= 60` -> `70`), click **Save Changes**, then click **Stage All (.)**.
   - `2:10 – 3:00` **Create Commits**: Enter `"Update passing threshold"` and click **Commit**.
   - `3:00 – 3:50` **Create & Switch Branches**: Go to **Branches & Merge**, create `feature-grading`, click **Checkout**, edit `notes.txt`, stage, and commit.
   - `3:50 – 4:40` **Merge & Commit Graph**: Checkout `main`, merge `feature-grading`, and inspect **History & Graph** + **Diff Viewer**.
   - `4:40 – 5:20` **Reset Changes**: Click **Undo Last Commit** (`branchlite reset`) and show files remain intact.
   - `5:20 – 6:15` **Resolve Merge Conflicts**: Edit `notes.txt` differently on `main` and `feature-grading`, merge to trigger the conflict detector, inspect `<<<<<<< HEAD` / `>>>>>>>`, resolve, and click **Complete Merge Commit**.
4. Export/save the recording to:
   ```
   gui/demo_assets/tutorial.mp4
   ```
5. Refresh `http://127.0.0.1:5000/demo` — the video player will automatically detect `tutorial.mp4`, enable chapter jumping, and sync `tutorial.vtt` captions.
