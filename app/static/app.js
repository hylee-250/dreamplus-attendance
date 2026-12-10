let toastTimer;
function showToast(message) {
  const box = document.getElementById("toast");
  box.innerHTML = "";
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = message;
  box.appendChild(el);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (box.innerHTML = ""), 2000);
}

document.body.addEventListener("toast", (e) => {
  showToast(e.detail.message);
  if (navigator.vibrate) navigator.vibrate(12);
});
document.body.addEventListener("htmx:responseError", () => showToast("저장하지 못했어요. 잠시 후 다시 시도해 주세요."));
document.body.addEventListener("htmx:sendError", () => showToast("인터넷 연결을 확인해 주세요."));

// Phone keyboards lift a fixed bottom bar into the middle of the text being written, so hide the tabs while typing.
const TYPING = 'textarea, select, input:not([type="checkbox"]):not([type="radio"]):not([type="button"]):not([type="submit"]):not([type="hidden"])';
let typingTimer;
document.addEventListener("focusin", (e) => {
  if (!e.target.matches?.(TYPING)) return;
  clearTimeout(typingTimer);
  document.body.classList.add("is-typing");
});
document.addEventListener("focusout", () => {
  // Focus jumping between fields fires focusout then focusin; wait so the tabs don't flash.
  typingTimer = setTimeout(() => {
    if (!document.activeElement?.matches?.(TYPING)) document.body.classList.remove("is-typing");
  }, 150);
});

function autoGrow(ta) {
  ta.style.height = "auto";
  ta.style.height = ta.scrollHeight + 2 + "px";
}
document.querySelectorAll("textarea.autogrow").forEach((ta) => {
  autoGrow(ta);
  ta.addEventListener("input", () => autoGrow(ta));
});
// Textareas inside a closed <details> measure 0px, so size them again when it opens.
document.addEventListener("toggle", (e) => {
  if (e.target.open) e.target.querySelectorAll("textarea.autogrow").forEach(autoGrow);
}, true);

document.addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-copy]");
  if (!btn) return;
  const text = document.getElementById(btn.dataset.copy).value;
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }
  showToast("복사했어요. 카톡에 붙여넣기 하세요.");
});

function setupImageExport({ button, card, filename }) {
  const btn = document.getElementById(button);
  const el = document.getElementById(card);
  if (!btn || !el) return;
  const dialog = document.getElementById("image-dialog");
  const preview = document.getElementById("image-preview");
  const download = document.getElementById("image-download");
  const share = document.getElementById("image-share");
  let file = null;

  btn.addEventListener("click", async () => {
    btn.disabled = true;
    btn.querySelector(".when-idle").classList.add("hidden");
    btn.querySelector(".when-busy").classList.remove("hidden");
    try {
      await document.fonts.ready;
      const blob = await modernScreenshot.domToBlob(el, { scale: 2, backgroundColor: "#f5f0e6", type: "image/png" });
      const url = URL.createObjectURL(blob);
      file = new File([blob], filename, { type: "image/png" });
      preview.src = url;
      download.href = url;
      download.download = filename;
      share.classList.toggle("hidden", !(navigator.canShare && navigator.canShare({ files: [file] })));
      dialog.showModal();
    } catch (err) {
      console.error(err);
      showToast("이미지를 만들지 못했어요. 다시 시도해 주세요.");
    } finally {
      btn.disabled = false;
      btn.querySelector(".when-idle").classList.remove("hidden");
      btn.querySelector(".when-busy").classList.add("hidden");
    }
  });

  share.addEventListener("click", async () => {
    if (!file) return;
    try {
      await navigator.share({ files: [file], title: filename });
    } catch {}
  });
}

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}
