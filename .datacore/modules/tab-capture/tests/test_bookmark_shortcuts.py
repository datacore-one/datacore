"""Bookmark shortcuts: Cmd+D saves the current page to inbox.org, Cmd+Shift+D
asks for a note first and stores it with the entry.

  - host (`lib/host.py bookmark_tab`): one TODO entry per page, under the
    "* Inbox" section; the note goes in the entry's body; a note given for a
    page already in the inbox is added to that entry instead of a second
    entry; a page already saved without a note is not saved twice; internal
    browser pages are refused;
  - manifest: declares both commands with Command+D / Command+Shift+D;
  - background (`extension/background.js`, run under node with a fake
    `chrome`): the plain command sends the active tab to the host and shows
    the result on the toolbar badge; the note command opens the note dialog
    for that tab and saves nothing until the dialog does;
  - note dialog (`extension/note.js`): Save sends the tab and the note.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1]
HOST = MODULE / "lib" / "host.py"
EXT = MODULE / "extension"

PAGE = {"title": "An article", "url": "https://example.org/article"}


def _host():
    spec = importlib.util.spec_from_file_location("tab_host_bookmark", HOST)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def inbox(tmp_path):
    p = tmp_path / "inbox.org"
    p.write_text("#+TITLE: Inbox\n\n* Inbox\n** TODO Existing task\n\n* Later section\n", encoding="utf-8")
    return p


def _cfg(inbox):
    cfg = json.loads((MODULE / "lib" / "config.json").read_text(encoding="utf-8"))
    cfg["inbox_path"] = str(inbox)
    return cfg


def _section(text):
    """The text of the * Inbox section only."""
    start = text.index("* Inbox\n")
    end = text.index("* Later section")
    return text[start:end]


def test_plain_bookmark_lands_in_inbox_section(inbox):
    res = _host().bookmark_tab(PAGE, "", _cfg(inbox))
    assert res["success"] and res["status"] == "saved", res
    section = _section(inbox.read_text(encoding="utf-8"))
    assert f"** TODO [[{PAGE['url']}][{PAGE['title']}]]" in section
    assert f":SOURCE: {PAGE['url']}" in section


def test_note_is_stored_in_the_entry_body(inbox):
    note = "Read before Monday\n* and summarise for the team"
    res = _host().bookmark_tab(PAGE, note, _cfg(inbox))
    assert res["success"] and res["status"] == "saved", res
    text = inbox.read_text(encoding="utf-8")
    entry = text[text.index(f"[[{PAGE['url']}]"):text.index("* Later section")]
    assert "Read before Monday" in entry
    assert "and summarise for the team" in entry
    # A note line must never become an org heading of its own.
    assert not any(l.startswith("*") for l in entry.splitlines()[1:]), entry


def test_same_page_twice_is_one_entry(inbox):
    host, cfg = _host(), _cfg(inbox)
    host.bookmark_tab(PAGE, "", cfg)
    res = host.bookmark_tab(PAGE, "", cfg)
    assert res["success"] and res["status"] == "duplicate", res
    assert inbox.read_text(encoding="utf-8").count(f":SOURCE: {PAGE['url']}") == 1


def test_note_on_already_saved_page_is_added_to_that_entry(inbox):
    host, cfg = _host(), _cfg(inbox)
    host.bookmark_tab(PAGE, "", cfg)
    res = host.bookmark_tab(PAGE, "Ask the team about this", cfg)
    assert res["success"] and res["status"] == "note_added", res
    text = inbox.read_text(encoding="utf-8")
    assert text.count(f":SOURCE: {PAGE['url']}") == 1
    entry = text[text.index(f"[[{PAGE['url']}]"):text.index("* Later section")]
    assert "Ask the team about this" in entry


def test_internal_page_is_refused(inbox):
    before = inbox.read_text(encoding="utf-8")
    res = _host().bookmark_tab({"title": "Settings", "url": "brave://settings"}, "x", _cfg(inbox))
    assert res["success"] is False and res["status"] == "filtered", res
    assert inbox.read_text(encoding="utf-8") == before


def test_host_main_answers_the_bookmark_action(inbox, tmp_path):
    """The native-messaging entry point routes action=bookmark."""
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(_cfg(inbox)), encoding="utf-8")
    script = tmp_path / "run_host.py"
    script.write_text(
        "import importlib.util,sys\n"
        f"spec=importlib.util.spec_from_file_location('h', {str(HOST)!r})\n"
        "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        f"m.CONFIG_PATH={str(cfg_path)!r}\n"
        f"m.LOG_PATH={str(tmp_path / 'host.log')!r}\n"
        "m.LOGGING=True\n"
        "m.main()\n", encoding="utf-8")
    payload = json.dumps({"action": "bookmark", "tab": PAGE, "note": "hi"}).encode()
    import struct
    r = subprocess.run(["python3", str(script)], input=struct.pack("=I", len(payload)) + payload,
                       capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr.decode()
    out = json.loads(r.stdout[4:].decode())
    assert out["success"] and out["status"] == "saved", out
    log = (tmp_path / "host.log").read_text(encoding="utf-8")
    assert "bookmark" in log and "saved" in log, log
    assert PAGE["url"] not in log, "the log must not record which pages were visited"


def test_manifest_declares_both_shortcuts():
    m = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))
    cmds = m["commands"]
    assert cmds["bookmark-page"]["suggested_key"]["mac"] == "Command+D"
    assert cmds["bookmark-with-note"]["suggested_key"]["mac"] == "Command+Shift+D"
    assert m["background"]["service_worker"] == "background.js"


BG_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const log = { sent: [], windows: [], badge: [], toasts: [] };
const listeners = { command: [], message: [] };
const ACTIVE = { id: 7, url: 'https://example.org/article', title: 'An article', windowId: 1 };
const chrome = {
  runtime: { lastError: null,
    sendNativeMessage(host, msg, cb) { log.sent.push(msg);
      setTimeout(() => cb({ success: true, status: 'saved' }), 0); },
    onMessage: { addListener(fn) { listeners.message.push(fn); } },
    getURL(p) { return 'chrome-extension://x/' + p; } },
  commands: { onCommand: { addListener(fn) { listeners.command.push(fn); } } },
  tabs: { async query(q) { return [ACTIVE]; }, async get(id) { return ACTIVE; } },
  windows: { async create(o) { log.windows.push(o); return { id: 2 }; },
             async get(id) { return { left: 0, top: 0, width: 1400, height: 900 }; } },
  action: { async setBadgeText(o) { log.badge.push(o.text); }, async setBadgeBackgroundColor() {},
            async setTitle() {} },
  scripting: { async executeScript(o) { log.toasts.push({ tabId: o.target.tabId, args: o.args }); } } };
const ctx = { chrome, setTimeout, clearTimeout, console, URLSearchParams, encodeURIComponent };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
(async () => {
  for (const fn of listeners.command) await fn(process.argv[3], ACTIVE);
  await new Promise(r => setTimeout(r, 30));
  process.stdout.write(JSON.stringify(log));
})();
"""


def _node():
    node = shutil.which("node")
    if node is None:
        pytest.fail("node is required to run the extension under test")
    return node


def _run_bg(tmp_path, command):
    h = tmp_path / "bg_harness.js"
    h.write_text(BG_HARNESS, encoding="utf-8")
    r = subprocess.run([_node(), str(h), str(EXT / "background.js"), command],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_plain_command_saves_active_tab_and_shows_badge(tmp_path):
    log = _run_bg(tmp_path, "bookmark-page")
    assert log["sent"] == [{"action": "bookmark", "tab": PAGE, "note": ""}], log
    assert log["windows"] == [], "the plain shortcut must not open a dialog"
    assert log["badge"] and log["badge"][0], "no feedback on the toolbar badge"
    # The badge is invisible when the icon is not pinned: the page says it too.
    assert log["toasts"] and log["toasts"][0]["tabId"] == 7, log
    assert "Saved" in json.dumps(log["toasts"][0]["args"]), log


def test_manifest_can_show_the_message_on_the_page():
    m = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))
    assert {"activeTab", "scripting"} <= set(m["permissions"]), m["permissions"]


def test_note_command_opens_dialog_and_saves_nothing_yet(tmp_path):
    log = _run_bg(tmp_path, "bookmark-with-note")
    assert log["sent"] == [], "saved before the note was given"
    assert len(log["windows"]) == 1
    url = log["windows"][0]["url"]
    assert url.startswith("note.html") or "note.html" in url
    assert "tabId=7" in url


NOTE_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const els = {};
function el(id) {
  if (!els[id]) els[id] = { id, textContent: '', value: '', className: '', disabled: false, handlers: {},
    classList: { s: new Set(), add(c) { this.s.add(c); }, remove(c) { this.s.delete(c); } },
    addEventListener(ev, fn) { this.handlers[ev] = fn; }, focus() {} };
  return els[id];
}
const ACTIVE = { id: 7, url: 'https://example.org/article', title: 'An article' };
const log = { messages: [], closed: false };
const chrome = {
  runtime: { lastError: null,
    sendMessage(msg, cb) { log.messages.push(msg); setTimeout(() => cb && cb({ success: true, status: 'saved' }), 0); } },
  tabs: { async get(id) { return ACTIVE; } } };
const doc = { getElementById: el, addEventListener(ev, fn) { doc.handlers[ev] = fn; }, handlers: {} };
const ctx = { document: doc, chrome, window: { close() { log.closed = true; } },
  location: { search: '?tabId=7' }, URLSearchParams, setTimeout, console };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
(async () => {
  await new Promise(r => setTimeout(r, 10));
  el('note').value = 'Summarise this';
  await el('save').handlers.click();
  await new Promise(r => setTimeout(r, 1500));
  process.stdout.write(JSON.stringify(log));
})();
"""


def test_note_dialog_save_sends_tab_and_note(tmp_path):
    h = tmp_path / "note_harness.js"
    h.write_text(NOTE_HARNESS, encoding="utf-8")
    r = subprocess.run([_node(), str(h), str(EXT / "note.js")], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    log = json.loads(r.stdout)
    assert log["messages"] == [{"action": "bookmark", "tab": PAGE, "note": "Summarise this"}], log
    assert log["closed"], "the dialog stayed open after a successful save"


def test_host_imported_by_a_test_does_not_write_the_real_log(tmp_path, monkeypatch):
    """Only the host Brave starts writes host.log; a test calling main() must not."""
    host = _host()
    real_log = tmp_path / "real-host.log"
    monkeypatch.setattr(host, "LOG_PATH", str(real_log))
    monkeypatch.setattr(host, "read_message", lambda: {"action": "ping"})
    monkeypatch.setattr(host, "send_message", lambda m: None)
    host.main()
    assert not real_log.exists(), "an imported host wrote the log"
