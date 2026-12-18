const HOST_NAME = "com.datacore.tab_capture";

const FILTERED_PREFIXES = [
  "brave://", "chrome://", "about:", "chrome-extension://", "devtools://",
  "chrome-untrusted://", "view-source:"
];

function isFiltered(url) {
  return FILTERED_PREFIXES.some(p => url.startsWith(p));
}

async function captureTabs() {
  const allTabs = await chrome.tabs.query({});
  const tabs = allTabs
    .filter(t => t.url && !isFiltered(t.url))
    .map(t => ({ title: t.title || t.url, url: t.url, id: t.id }));

  if (tabs.length === 0) {
    return { success: true, count: 0, duplicates_skipped: 0, tabIds: [] };
  }

  const message = {
    action: "capture",
    tabs: tabs.map(t => ({ title: t.title, url: t.url }))
  };

  return new Promise((resolve, reject) => {
    chrome.runtime.sendNativeMessage(HOST_NAME, message, (response) => {
      if (chrome.runtime.lastError) {
        reject(new Error(chrome.runtime.lastError.message));
        return;
      }
      response.tabIds = tabs.map(t => t.id);
      resolve(response);
    });
  });
}

async function closeTabs(tabIds) {
  // Don't close the currently active tab in the current window
  const [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const toClose = tabIds.filter(id => !activeTab || id !== activeTab.id);
  if (toClose.length > 0) {
    await chrome.tabs.remove(toClose);
  }
}

// --- Bookmark one page: Cmd+D (save) and Cmd+Shift+D (save with a note) ---

const DEFAULT_TITLE = "Datacore Tab Capture";
const BADGE_MS = 2500;
let badgeTimer = null;

function sendToHost(message) {
  return new Promise(resolve => {
    chrome.runtime.sendNativeMessage(HOST_NAME, message, response => {
      if (chrome.runtime.lastError) {
        resolve({ success: false, status: "error", error: chrome.runtime.lastError.message });
        return;
      }
      resolve(response || { success: false, status: "error", error: "No answer from the native host" });
    });
  });
}

function refuseInternal() {
  return { success: false, status: "filtered", error: "This page cannot be saved (internal browser page)" };
}

async function bookmark(tab, note) {
  if (!tab || !tab.url || isFiltered(tab.url)) return refuseInternal();
  return sendToHost({
    action: "bookmark",
    tab: { title: tab.title || tab.url, url: tab.url },
    note: note || ""
  });
}

// A short message on the page itself. The toolbar badge alone is invisible
// when the extension's icon is not pinned. Runs in the page; must be
// self-contained. Pages the browser protects (brave://, the store) refuse it.
function pageToast(text, ok) {
  const id = "datacore-tab-capture-toast";
  document.getElementById(id)?.remove();
  const host = document.createElement("div");
  host.id = id;
  const root = host.attachShadow({ mode: "closed" });
  const box = document.createElement("div");
  box.textContent = text;
  box.style.cssText = [
    "position:fixed", "top:16px", "right:16px", "z-index:2147483647",
    "padding:10px 14px", "border-radius:8px", "max-width:360px",
    "font:500 13px/1.35 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif",
    "color:#fff", `background:${ok ? "#15803d" : "#b91c1c"}`,
    "box-shadow:0 6px 24px rgba(0,0,0,.25)", "transition:opacity .3s", "opacity:1"
  ].join(";");
  root.appendChild(box);
  document.documentElement.appendChild(host);
  setTimeout(() => { box.style.opacity = "0"; }, 2200);
  setTimeout(() => host.remove(), 2600);
}

async function toastOnPage(tab, text, ok) {
  if (!tab || tab.id == null) return;
  try {
    await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: pageToast, args: [text, ok] });
  } catch (_) { /* protected page: the badge still shows the result */ }
}

// Feedback for the shortcut, which has no window of its own: a message on
// the page, and the toolbar badge ✓ saved / + note added / = already in
// inbox / ! failed.
async function showResult(result, tab) {
  const ok = result && result.success;
  const status = result && result.status;
  const [text, color, title] =
    !ok ? ["!", "#dc2626", `Not saved: ${(result && result.error) || "unknown error"}`]
    : status === "duplicate" ? ["=", "#6b7280", "Already in inbox.org"]
    : status === "note_added" ? ["+", "#16a34a", "Already in inbox.org — note added"]
    : ["✓", "#16a34a", "Saved to inbox.org"];
  await toastOnPage(tab, title, ok);
  await chrome.action.setBadgeBackgroundColor({ color });
  await chrome.action.setBadgeText({ text });
  await chrome.action.setTitle({ title });
  clearTimeout(badgeTimer);
  badgeTimer = setTimeout(() => {
    chrome.action.setBadgeText({ text: "" });
    chrome.action.setTitle({ title: DEFAULT_TITLE });
  }, BADGE_MS);
}

async function openNoteDialog(tab) {
  const width = 440, height = 280;
  const opts = { url: `note.html?tabId=${tab.id}`, type: "popup", width, height, focused: true };
  try {
    const win = await chrome.windows.get(tab.windowId);
    opts.left = Math.max(0, win.left + Math.round((win.width - width) / 2));
    opts.top = Math.max(0, win.top + 90);
  } catch (_) { /* let the browser place it */ }
  await chrome.windows.create(opts);
}

chrome.commands.onCommand.addListener(async (command, tab) => {
  if (!tab) [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (command === "bookmark-page") {
    await showResult(await bookmark(tab, ""), tab);
  } else if (command === "bookmark-with-note") {
    if (!tab || !tab.url || isFiltered(tab.url)) {
      await showResult(refuseInternal(), tab);
      return;
    }
    await openNoteDialog(tab);
  }
});

// Listen for messages from the popup and the note dialog
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg.action === "bookmark") {
    bookmark(msg.tab, msg.note)
      .then(async result => { await showResult(result); sendResponse(result); })
      .catch(err => sendResponse({ success: false, status: "error", error: err.message }));
    return true;
  }
  if (msg.action === "capture") {
    captureTabs()
      .then(result => sendResponse(result))
      .catch(err => sendResponse({ success: false, error: err.message }));
    return true; // async response
  }
  if (msg.action === "closeTabs") {
    closeTabs(msg.tabIds)
      .then(() => sendResponse({ success: true }))
      .catch(err => sendResponse({ success: false, error: err.message }));
    return true;
  }
});
