// Note dialog for Cmd+Shift+D: shows the page, takes a note/instruction,
// and hands both to the background worker, which saves them to inbox.org.

const titleEl = document.getElementById("page-title");
const urlEl = document.getElementById("page-url");
const noteEl = document.getElementById("note");
const saveBtn = document.getElementById("save");
const cancelBtn = document.getElementById("cancel");
const hintEl = document.getElementById("hint");
const statusEl = document.getElementById("status");

const tabId = Number(new URLSearchParams(location.search).get("tabId"));
let page = null;

function showStatus(text, kind) {
  hintEl.classList.add("hidden");
  statusEl.classList.remove("hidden");
  statusEl.textContent = text;
  statusEl.className = `status ${kind || ""}`;
}

const loaded = chrome.tabs.get(tabId).then(tab => {
  page = { title: tab.title || tab.url, url: tab.url };
  titleEl.textContent = page.title;
  urlEl.textContent = page.url;
  noteEl.focus();
}).catch(err => {
  showStatus(`That tab is gone: ${err.message}`, "error");
  saveBtn.disabled = true;
});

async function save() {
  await loaded;
  if (!page || saveBtn.disabled) return;
  saveBtn.disabled = true;
  showStatus("Saving…");
  const result = await new Promise(resolve =>
    chrome.runtime.sendMessage({ action: "bookmark", tab: page, note: noteEl.value }, resolve));
  if (!result || !result.success) {
    showStatus((result && result.error) || "Not saved", "error");
    saveBtn.disabled = false;
    return;
  }
  const text = result.status === "note_added" ? "Already in inbox — note added"
    : result.status === "duplicate" ? "Already in inbox"
    : "Saved to inbox";
  showStatus(text, "success");
  setTimeout(() => window.close(), 700);
}

saveBtn.addEventListener("click", save);
cancelBtn.addEventListener("click", () => window.close());
document.addEventListener("keydown", e => {
  if (e.key === "Escape") { e.preventDefault(); window.close(); }
  else if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); save(); }
});
