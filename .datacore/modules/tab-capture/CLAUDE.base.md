# Tab Capture Module

Browser tab capture to GTD inbox via Chromium Native Messaging.

## Setup

```bash
python3 .datacore/modules/tab-capture/lib/install.py
```

Then load the unpacked extension in your browser at `brave://extensions` or `chrome://extensions`.

## How It Works

1. Click the toolbar icon in Brave/Chrome
2. All tabs across all windows are captured
3. Internal pages (brave://, chrome://, about:) are filtered out
4. Duplicate URLs already in inbox.org are skipped
5. New tabs appended as TODO entries to inbox.org
6. Popup asks "Close captured tabs?" — Yes closes them, No keeps them open

## Bookmark one page (keyboard)

- **Cmd+D** (Ctrl+D elsewhere) — saves the current page as a TODO entry in inbox.org.
  Replaces Brave's own bookmark shortcut. The toolbar badge shows the result for a
  moment: ✓ saved, = already in inbox, + note added, ! failed (hover for the reason).
- **Cmd+Shift+D** — opens a small dialog for a note or instruction; Enter saves,
  Shift+Enter adds a line, Esc cancels. The note becomes the entry's body text.
  A note for a page already in the inbox is added to that entry, never a second one.

Setup on a Mac takes two steps, both needed:

1. `brave://extensions/shortcuts`: set "Save this page to inbox.org" to ⌘D and
   "… with a note" to ⇧⌘D. The browser never pre-assigns a key it uses itself.
2. `brave://settings/system/shortcuts`: remove ⌘D from "Bookmark this tab" and ⇧⌘D
   from "Bookmark all tabs". Without this, Brave's bookmark popup still wins on a real
   key press, even though step 1 shows the binding.

A green or red message at the top right of the page says whether the page was saved.
Every call to the native host is logged, without page addresses, to
`.datacore/state/tab-capture/host.log` (git-ignored). An empty log after a key press
means the key never reached the extension.

After changing extension files, press the reload icon on the extension's card at
`brave://extensions`.

## Configuration

Edit `.datacore/modules/tab-capture/lib/config.json`:

- `inbox_path` — path to inbox.org (default: `~/Data/0-personal/org/inbox.org`)
- `filtered_prefixes` — URL prefixes to skip

## Files

- `extension/` — Chromium extension (manifest.json, background.js: shortcuts; popup: capture all tabs; note.html/note.js: note dialog)
- `lib/host.py` — Native Messaging host script
- `lib/install.py` — Cross-platform installer
- `lib/config.json` — Configuration
