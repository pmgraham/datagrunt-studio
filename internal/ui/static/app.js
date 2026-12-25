/* Progressive enhancement script for Datagrunt Studio (<150 LOC, zero innerHTML). */
(function () {
  "use strict";

  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const colorMeta = document.querySelector('meta[name="color-scheme"]');

  // Attach CSRF token to every HTMX request automatically.
  document.addEventListener("htmx:configRequest", (evt) => {
    if (csrfMeta && csrfMeta.content) {
      evt.detail.headers["X-CSRF-Token"] = csrfMeta.content;
    }
  });

  // Allow HTMX to swap server-rendered inline error banners on 400/422/404 HTML responses.
  document.addEventListener("htmx:beforeSwap", (evt) => {
    const status = evt.detail && evt.detail.xhr ? evt.detail.xhr.status : 0;
    const ct = evt.detail && evt.detail.xhr ? evt.detail.xhr.getResponseHeader("Content-Type") || "" : "";
    if ((status === 400 || status === 404 || status === 422) && ct.includes("text/html")) {
      evt.detail.shouldSwap = true;
      evt.detail.isError = false;
    }
  });

  // Surface HTMX HTTP and network errors as visible toasts instead of failing silently.
  document.addEventListener("htmx:responseError", (evt) => {
    if (isNotebooksRequest(evt)) {
      setNotebooksLoading(false);
    }
    const status = evt.detail && evt.detail.xhr ? evt.detail.xhr.status : 0;
    const message =
      status === 413
        ? "Upload exceeds server size limit."
        : "Request failed (HTTP " + status + ").";
    showToast(message, "error");
  });

  document.addEventListener("htmx:sendError", (evt) => {
    if (isNotebooksRequest(evt)) {
      setNotebooksLoading(false);
    }
    showToast("Network error while contacting Datagrunt Studio.", "error");
  });

  // Scroll rationalization results cleanly to the top of the pane once swapped.
  document.addEventListener("htmx:afterSwap", (evt) => {
    const target = evt.detail && evt.detail.target;
    if (target && target.id === "pdf-rationalize-results") {
      target.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  });

  // Clear inline API key inputs after rationalization requests so secrets do not linger in the DOM.
  document.addEventListener("htmx:afterRequest", (evt) => {
    const elt = evt.detail && evt.detail.elt;
    if (elt && elt.id === "pdf-rationalize-form") {
      const primaryKey = document.getElementById("rat-api-key");
      if (primaryKey) primaryKey.value = "";
      const secondaryKey = document.getElementById("rat-key-2");
      if (secondaryKey) secondaryKey.value = "";
    }
    if (elt && elt.id === "notebook-create-form" && evt.detail && evt.detail.successful) {
      elt.reset();
    }
  });

  // Two-state dark-mode toggle following modern-web-guidance (dark-mode-toggle).
  function applyScheme(value) {
    if (colorMeta) {
      colorMeta.content = value || "light dark";
    }
  }

  function currentSystemDark() {
    return window.matchMedia("(prefers-color-scheme: dark)").matches;
  }

  function toggleTheme() {
    let stored = null;
    try {
      stored = localStorage.getItem("color-scheme");
    } catch (_) {
      stored = null;
    }
    const currentlyDark = stored ? stored === "dark" : currentSystemDark();
    const target = currentlyDark ? "light" : "dark";
    const systemScheme = currentSystemDark() ? "dark" : "light";

    try {
      if (target === systemScheme) {
        localStorage.removeItem("color-scheme");
        applyScheme("light dark");
      } else {
        localStorage.setItem("color-scheme", target);
        applyScheme(target);
      }
    } catch (_) {
      applyScheme(target);
    }
  }

  window.addEventListener("storage", (evt) => {
    if (evt.key === "color-scheme") {
      applyScheme(evt.newValue || "light dark");
    }
  });

  // Native <dialog> helper with Safari fallback when closedBy is unsupported.
  function setupDialogFallback(dialog) {
    if (!dialog || "closedBy" in HTMLDialogElement.prototype) return;
    dialog.addEventListener("click", (evt) => {
      if (evt.target !== dialog) return;
      const rect = dialog.getBoundingClientRect();
      const inside =
        rect.top <= evt.clientY &&
        evt.clientY <= rect.top + rect.height &&
        rect.left <= evt.clientX &&
        evt.clientX <= rect.left + rect.width;
      if (!inside) dialog.close();
    });
  }

  const importDialog = document.getElementById("import-dialog");
  setupDialogFallback(importDialog);
  const keysDialog = document.getElementById("keys-dialog");
  setupDialogFallback(keysDialog);
  const lightboxDialog = document.getElementById("pdf-image-lightbox");
  setupDialogFallback(lightboxDialog);

  // Toast notifications built safely with textContent (never innerHTML).
  function showToast(message, level) {
    const stack = document.getElementById("toast-stack");
    if (!stack || !message) return;
    const item = document.createElement("div");
    item.setAttribute("role", "status");
    item.className =
      "px-3.5 py-2.5 rounded-lg border text-xs font-medium shadow-lg bg-panel " +
      (level === "error"
        ? "border-red-500/40 text-danger"
        : "border-strong text-ink");
    item.textContent = message;
    stack.appendChild(item);
    window.setTimeout(() => item.remove(), 4200);
  }

  document.addEventListener("studio:toast", (evt) => {
    const detail = evt.detail || {};
    showToast(detail.message || "", detail.level || "info");
  });

  document.addEventListener("studio:close-import", () => {
    if (importDialog && importDialog.open) importDialog.close();
  });

  // Marimo notebooks shell toggling, lazy iframe loading, and zero-new-tab navigation.
  function extractSameOriginNotebookPath(rawUrl, baseHref) {
    try {
      const parsed = new URL(rawUrl, baseHref || window.location.href);
      if (parsed.origin !== window.location.origin) return null;
      if (parsed.pathname === "/notebooks" || parsed.pathname.startsWith("/notebooks/")) {
        return parsed.pathname + parsed.search + parsed.hash;
      }
    } catch (_) {
      return null;
    }
    return null;
  }

  const MARIMO_FILE_MUTATION_PATHS = new Set([
    "/notebooks/api/kernel/rename",
    "/notebooks/api/files/move",
    "/notebooks/api/files/create",
    "/notebooks/api/files/delete",
    "/notebooks/api/files/copy",
    "/notebooks/api/kernel/save",
  ]);
  let railRefreshSeq = 0;

  function notebookFilenameFromUrl(url) {
    try {
      const parsed = new URL(url, window.location.href);
      const raw = parsed.searchParams.get("file") || "";
      return raw ? raw.split(/[\\/]/).pop() || "" : "";
    } catch (_) {
      return "";
    }
  }

  function isMarimoFileMutationUrl(rawUrl, baseHref) {
    if (!rawUrl) return false;
    try {
      const parsed = new URL(rawUrl, baseHref || window.location.href);
      if (parsed.origin !== window.location.origin) return false;
      return MARIMO_FILE_MUTATION_PATHS.has(parsed.pathname);
    } catch (_) {
      return false;
    }
  }

  function extractFilenameFromMutationBody(body) {
    if (typeof body !== "string" || !body) return "";
    try {
      const data = JSON.parse(body);
      if (!data || typeof data !== "object") return "";
      for (const key of ["filename", "dst_path", "new_path"]) {
        const val = data[key];
        if (typeof val === "string") {
          const trimmed = val.trim();
          if (trimmed) return trimmed.split(/[\\/]/).pop() || "";
        }
      }
    } catch (_) {
      return "";
    }
    return "";
  }

  async function refreshNotebooksRail(activeFilename) {
    const seq = ++railRefreshSeq;
    const url = activeFilename
      ? "/notebooks-control/rail?file=" + encodeURIComponent(activeFilename)
      : "/notebooks-control/rail";
    try {
      const resp = await fetch(url, { credentials: "same-origin" });
      if (seq !== railRefreshSeq || !resp.ok) return;
      const html = await resp.text();
      if (seq !== railRefreshSeq) return;
      if (document.getElementById("notebooks-rail")) {
        htmx.swap("#notebooks-rail", html, { swapStyle: "outerHTML" });
      }
    } catch (_) {
      // Non-fatal background rail refresh; next mutation or reload resyncs.
    }
  }

  function syncMarimoHeader(url, filename) {
    const popout = document.getElementById("marimo-popout");
    const activeName = document.getElementById("marimo-active-name");
    if (popout && url) {
      popout.setAttribute("href", url);
    }
    if (activeName) {
      const display = filename || notebookFilenameFromUrl(url || "");
      activeName.textContent = display || "Marimo Notebooks";
    }
  }

  function syncMarimoFrameState(frame, refreshRail, hintFilename) {
    try {
      const win = frame && frame.contentWindow;
      if (!win) return;
      const currentPath = extractSameOriginNotebookPath(win.location.href, window.location.href);
      const activeFile = hintFilename || (currentPath ? notebookFilenameFromUrl(currentPath) : "");
      if (currentPath) {
        frame.dataset.loadedUrl = currentPath;
        syncMarimoHeader(currentPath, activeFile);
      } else if (activeFile) {
        syncMarimoHeader(frame.dataset.loadedUrl || "", activeFile);
      }
      if (refreshRail) {
        refreshNotebooksRail(activeFile);
      }
    } catch (_) {
      // Ignore transient about:blank or cross-origin frames safely.
    }
  }

  function navigateMarimoFrame(frame, nextPath) {
    if (!frame || !nextPath) return;
    frame.dataset.loadedUrl = nextPath;
    syncMarimoHeader(nextPath, "");
    frame.setAttribute("src", nextPath);
  }

  function attachMarimoFrameInterceptors(frame) {
    if (!frame) return;
    try {
      const win = frame.contentWindow;
      const doc = frame.contentDocument;
      if (!win || !doc) return;

      syncMarimoFrameState(frame, false, "");

      if (!win.__studioHistoryPatched && win.history) {
        if (typeof win.history.replaceState === "function") {
          const origReplaceState = win.history.replaceState;
          win.history.replaceState = function () {
            const ret = origReplaceState.apply(win.history, arguments);
            syncMarimoFrameState(frame, false, "");
            return ret;
          };
        }
        if (typeof win.history.pushState === "function") {
          const origPushState = win.history.pushState;
          win.history.pushState = function () {
            const ret = origPushState.apply(win.history, arguments);
            syncMarimoFrameState(frame, false, "");
            return ret;
          };
        }
        win.__studioHistoryPatched = true;
      }

      if (!win.__studioFetchPatched && typeof win.fetch === "function") {
        const origFetch = win.fetch.bind(win);
        win.fetch = function (input, init) {
          const reqUrl = typeof input === "string" ? input : (input && input.url) || "";
          const method = ((init && init.method) || (input && input.method) || "GET").toUpperCase();
          const shouldSync =
            method === "POST" &&
            isMarimoFileMutationUrl(reqUrl, doc.baseURI || win.location.href);
          const hintFilename = shouldSync
            ? extractFilenameFromMutationBody(init && init.body)
            : "";
          const promise = origFetch(input, init);
          if (!shouldSync) return promise;
          return promise.then((resp) => {
            if (resp && resp.ok) {
              window.setTimeout(() => syncMarimoFrameState(frame, true, hintFilename), 0);
            }
            return resp;
          });
        };
        win.__studioFetchPatched = true;
      }

      if (!win.__studioOpenPatched && typeof win.open === "function") {
        const origOpen = win.open.bind(win);
        win.open = function (rawUrl, target, features) {
          const nextPath = extractSameOriginNotebookPath(rawUrl, doc.baseURI || win.location.href);
          if (nextPath) {
            navigateMarimoFrame(frame, nextPath);
            return win;
          }
          return origOpen(rawUrl, target, features);
        };
        win.__studioOpenPatched = true;
      }

      if (!doc.__studioClickPatched) {
        doc.addEventListener(
          "click",
          (evt) => {
            const anchor = evt.target && evt.target.closest ? evt.target.closest("a[href]") : null;
            if (!anchor) return;
            const targetAttr = (anchor.getAttribute("target") || "").trim().toLowerCase();
            if (!targetAttr || targetAttr === "_self") return;
            const nextPath = extractSameOriginNotebookPath(anchor.href, doc.baseURI || win.location.href);
            if (nextPath) {
              evt.preventDefault();
              evt.stopPropagation();
              navigateMarimoFrame(frame, nextPath);
            }
          },
          true
        );
        doc.__studioClickPatched = true;
      }
    } catch (_) {
      // Ignore transient about:blank or cross-origin frames safely.
    }
  }

  function isNotebooksPath(path) {
    return typeof path === "string" && (path.includes("/workspace/notebooks") || path.includes("/notebooks-control/"));
  }

  function isNotebooksRequest(evt) {
    const detail = evt && evt.detail;
    if (!detail) return false;
    const reqPath = detail.requestConfig && detail.requestConfig.path;
    if (isNotebooksPath(reqPath)) return true;
    const elt = detail.elt;
    if (!elt || typeof elt.getAttribute !== "function") return false;
    return (
      isNotebooksPath(elt.getAttribute("hx-get")) ||
      isNotebooksPath(elt.getAttribute("hx-post")) ||
      isNotebooksPath(elt.getAttribute("hx-delete"))
    );
  }

  function ensureMarimoLoadingOverlay() {
    const frame = document.getElementById("marimo-frame");
    if (!frame) return null;
    const existing = document.getElementById("marimo-loading-overlay");
    if (existing) return existing;

    const parent = frame.parentNode;
    if (!parent) return null;

    const stage = document.createElement("div");
    stage.className = "marimo-frame-stage";
    parent.insertBefore(stage, frame);
    stage.appendChild(frame);

    const overlay = document.createElement("div");
    overlay.id = "marimo-loading-overlay";
    overlay.className = "marimo-loading-overlay";
    overlay.setAttribute("role", "status");
    overlay.setAttribute("aria-live", "polite");
    overlay.hidden = true;

    const spinner = document.createElement("progress");
    spinner.setAttribute("aria-label", "Loading notebooks");
    spinner.className = "loading-spinner";

    const text = document.createElement("p");
    text.id = "marimo-loading-text";
    text.className = "text-xs font-medium text-ink-secondary";
    text.textContent = "Starting Marimo notebook server…";

    overlay.appendChild(spinner);
    overlay.appendChild(text);
    stage.appendChild(overlay);
    return overlay;
  }

  function setNotebooksLoading(visible, message) {
    const overlay = ensureMarimoLoadingOverlay();
    if (!overlay) return;
    if (typeof message === "string" && message) {
      const text = document.getElementById("marimo-loading-text");
      if (text) text.textContent = message;
    }
    overlay.hidden = !visible;
  }

  function optimisticallyShowNotebooks() {
    const main = document.getElementById("workspace-main");
    const shell = document.getElementById("notebooks-shell");
    const frame = document.getElementById("marimo-frame");
    if (!shell) return;
    if (main) main.hidden = true;
    shell.hidden = false;

    const nav = document.getElementById("workspace-mode-nav");
    if (nav) {
      const activeClasses = ["bg-panel", "text-ink", "shadow-xs", "border", "border-subtle"];
      const inactiveClasses = ["text-ink-secondary", "hover:text-ink", "border", "border-transparent"];
      nav.querySelectorAll("button").forEach((btn) => {
        const isNotebooksBtn = btn.getAttribute("hx-get") === "/workspace/notebooks";
        btn.classList.remove(...activeClasses, ...inactiveClasses);
        btn.classList.add(...(isNotebooksBtn ? activeClasses : inactiveClasses));
      });
    }

    if (!frame || !frame.dataset.loadedUrl) {
      setNotebooksLoading(true, "Starting Marimo notebook server…");
    }
  }

  const marimoFrameInit = document.getElementById("marimo-frame");
  if (marimoFrameInit) {
    if (!marimoFrameInit.getAttribute("src")) {
      ensureMarimoLoadingOverlay();
    }
    marimoFrameInit.addEventListener("load", () => {
      attachMarimoFrameInterceptors(marimoFrameInit);
      setNotebooksLoading(false);
    });
  }

  function showNotebooksShell(url, forceReload, navigate, filename) {
    const main = document.getElementById("workspace-main");
    const shell = document.getElementById("notebooks-shell");
    if (!shell) return;
    const frame = document.getElementById("marimo-frame");
    if (main) main.hidden = true;
    shell.hidden = false;

    let targetUrl = typeof url === "string" && url.startsWith("/notebooks/") ? url : "";
    if (forceReload && !targetUrl) {
      targetUrl = (frame && frame.dataset.loadedUrl) || "/notebooks/";
    }
    if (!targetUrl) {
      targetUrl = "/notebooks/";
    }

    const shouldLoad =
      forceReload ||
      !frame ||
      !frame.dataset.loadedUrl ||
      (navigate && frame.dataset.loadedUrl !== targetUrl);
    if (frame && shouldLoad) {
      frame.dataset.loadedUrl = targetUrl;
      syncMarimoHeader(targetUrl, filename || "");
      setNotebooksLoading(true, "Loading Marimo notebook…");
      frame.setAttribute("src", targetUrl);
    } else if (frame && frame.dataset.loadedUrl) {
      syncMarimoHeader(frame.dataset.loadedUrl, "");
      setNotebooksLoading(false);
    } else {
      setNotebooksLoading(false);
    }
  }

  function hideNotebooksShell() {
    setNotebooksLoading(false);
    const main = document.getElementById("workspace-main");
    const shell = document.getElementById("notebooks-shell");
    if (shell) shell.hidden = true;
    if (main) main.hidden = false;
  }

  document.addEventListener("studio:show-notebooks", (evt) => {
    const detail = evt.detail || {};
    showNotebooksShell(detail.url || "/notebooks/", false, Boolean(detail.navigate), detail.filename || "");
  });

  document.addEventListener("studio:reload-notebooks", (evt) => {
    const detail = evt.detail || {};
    const reloadUrl = detail.keepCurrent ? "" : (detail.url || "/notebooks/");
    showNotebooksShell(reloadUrl, true, true, detail.filename || "");
  });

  document.addEventListener("studio:hide-notebooks", () => {
    hideNotebooksShell();
  });

  // Global delegated click actions (zero inline onclick handlers under strict CSP).
  document.addEventListener("click", (evt) => {
    if (evt.target.closest('[hx-get="/workspace/tabular"], [hx-get="/workspace/pdf"], [hx-post="/session/reset"]')) {
      hideNotebooksShell();
    } else if (evt.target.closest('[hx-get="/workspace/notebooks"], [hx-post="/notebooks-control/open-sql"]')) {
      optimisticallyShowNotebooks();
    }
    const btn = evt.target.closest("[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;

    if (action === "toggle-theme") {
      toggleTheme();
    } else if (action === "open-import" && importDialog) {
      importDialog.showModal();
    } else if (action === "close-import" && importDialog) {
      importDialog.close();
    } else if (action === "open-keys" && keysDialog) {
      keysDialog.showModal();
    } else if (action === "close-keys" && keysDialog) {
      keysDialog.close();
    } else if (action === "insert-ident") {
      const editor = document.getElementById("sql-editor");
      const ident = btn.dataset.ident || "";
      if (editor && ident) {
        const start = editor.selectionStart ?? editor.value.length;
        const end = editor.selectionEnd ?? editor.value.length;
        const before = editor.value.slice(0, start);
        const lines = before.split("\n");
        const curLine = lines[lines.length - 1];
        const prevLine = lines.length > 1 ? lines[lines.length - 2].trim() : "";
        let text = ident;
        if (curLine === "" && /^select(\s+distinct)?$/i.test(prevLine)) {
          text = "  " + ident;
        }
        editor.value = before + text + editor.value.slice(end);
        editor.focus();
        editor.selectionStart = editor.selectionEnd = start + text.length;
      }
    } else if (action === "copy-target") {
      const targetId = btn.dataset.target;
      const el = targetId ? document.getElementById(targetId) : null;
      const text = el ? (el.value !== undefined ? el.value : el.textContent) : "";
      if (text && navigator.clipboard) {
        navigator.clipboard.writeText(text).then(() => showToast("Copied to clipboard", "info"));
      }
    } else if (action === "copy-text") {
      const text = btn.dataset.copy || "";
      if (text && navigator.clipboard) {
        navigator.clipboard.writeText(text).then(() => showToast("Copied SQL snippet", "info"));
      }
    } else if (action === "add-clean-step") {
      const list = document.getElementById("clean-steps-list");
      const tpl = document.getElementById("clean-step-template");
      if (list && tpl && tpl.content) {
        list.appendChild(tpl.content.cloneNode(true));
      }
    } else if (action === "remove-clean-step") {
      const row = btn.closest("[data-clean-step]");
      if (row) row.remove();
    } else if (action === "add-rat-field") {
      const list = document.getElementById("rat-fields-list");
      const tpl = document.getElementById("rat-field-template");
      if (list && tpl && tpl.content) {
        list.appendChild(tpl.content.cloneNode(true));
      }
    } else if (action === "remove-rat-field") {
      const row = btn.closest("[data-rat-field]");
      const list = document.getElementById("rat-fields-list");
      if (row && list && list.querySelectorAll("[data-rat-field]").length > 1) {
        row.remove();
      }
    } else if (action === "apply-pdf-preset") {
      applyPDFPreset(btn.dataset.presetId || "");
    } else if (action === "open-lightbox" && lightboxDialog) {
      const img = document.getElementById("lightbox-img");
      const title = document.getElementById("lightbox-title");
      const dl = document.getElementById("lightbox-download");
      const src = btn.dataset.imgSrc || "";
      if (img && src) {
        img.src = src;
        img.alt = btn.dataset.imgTitle || "PDF image preview";
      }
      if (title) title.textContent = btn.dataset.imgTitle || "Image Preview";
      if (dl) dl.href = btn.dataset.imgDownload || src;
      lightboxDialog.showModal();
    } else if (action === "close-lightbox" && lightboxDialog) {
      lightboxDialog.close();
    } else if (action === "switch-strip") {
      const strip = btn.closest("#pdf-image-strip");
      const target = btn.dataset.stripTarget || "pages";
      if (strip) {
        strip.querySelectorAll("[data-strip-pane]").forEach((pane) => {
          pane.hidden = pane.dataset.stripPane !== target;
        });
        strip.querySelectorAll('[data-action="switch-strip"]').forEach((tabBtn) => {
          const active = tabBtn.dataset.stripTarget === target;
          tabBtn.className = active
            ? "px-2 py-0.5 rounded text-[11px] font-medium bg-accent-soft text-accent border border-emerald-500/30 cursor-pointer"
            : "px-2 py-0.5 rounded text-[11px] font-medium bg-elevated text-ink-secondary border border-subtle hover:text-ink cursor-pointer";
        });
      }
    } else if (action === "switch-ref-pane") {
      const ref = btn.closest("#pdf-extracted-reference");
      const target = btn.dataset.refTarget || "markdown";
      if (ref) {
        ref.querySelectorAll("[data-ref-pane]").forEach((pane) => {
          pane.hidden = pane.dataset.refPane !== target;
        });
        ref.querySelectorAll('[data-action="switch-ref-pane"]').forEach((tabBtn) => {
          const active = tabBtn.dataset.refTarget === target;
          tabBtn.className = active
            ? "px-2 py-0.5 rounded text-[11px] font-medium bg-accent-soft text-accent border border-emerald-500/30 cursor-pointer"
            : "px-2 py-0.5 rounded text-[11px] font-medium bg-elevated text-ink-secondary border border-subtle hover:text-ink cursor-pointer";
        });
      }
    } else if (action === "switch-rat-output") {
      const card = btn.closest("#rat-results-card");
      const target = btn.dataset.ratTarget || "table";
      if (card) {
        card.querySelectorAll("[data-rat-out-pane]").forEach((pane) => {
          pane.hidden = pane.dataset.ratOutPane !== target;
        });
        card.querySelectorAll('[data-action="switch-rat-output"]').forEach((tabBtn) => {
          const active = tabBtn.dataset.ratTarget === target;
          tabBtn.className = active
            ? "px-2 py-0.5 rounded text-[11px] font-medium bg-accent-soft text-accent border border-emerald-500/30 cursor-pointer"
            : "px-2 py-0.5 rounded text-[11px] font-medium text-ink-secondary hover:text-ink border border-transparent cursor-pointer";
        });
      }
    }
  });

  function applyPDFPreset(presetId) {
    const dataEl = document.getElementById("pdf-presets-data");
    const list = document.getElementById("rat-fields-list");
    const tpl = document.getElementById("rat-field-template");
    if (!dataEl || !list || !tpl || !tpl.content) return;
    let presets = [];
    try {
      presets = JSON.parse(dataEl.textContent || "[]");
    } catch (_) {
      return;
    }
    const chosen = presets.find((p) => p.id === presetId);
    if (!chosen) return;

    const schemaInput = document.getElementById("rat-schema-name");
    const promptInput = document.getElementById("rat-prompt");
    if (schemaInput) schemaInput.value = chosen.schema_name || "ExtractedRecord";
    if (promptInput) promptInput.value = chosen.prompt || "";

    while (list.firstChild) {
      list.removeChild(list.firstChild);
    }
    for (const f of chosen.fields || []) {
      const frag = tpl.content.cloneNode(true);
      const nameEl = frag.querySelector('input[name="field_name"]');
      const typeEl = frag.querySelector('select[name="field_type"]');
      const reqEl = frag.querySelector('select[name="field_required"]');
      const keyEl = frag.querySelector('select[name="field_is_key"]');
      const descEl = frag.querySelector('input[name="field_description"]');
      if (nameEl) nameEl.value = f.name || "";
      if (typeEl) typeEl.value = f.field_type || "str";
      if (reqEl) reqEl.value = f.required ? "true" : "false";
      if (keyEl) keyEl.value = f.is_key ? "true" : "false";
      if (descEl) descEl.value = f.description || "";
      list.appendChild(frag);
    }
    showToast("Applied preset: " + chosen.label, "info");
  }

  // Cmd/Ctrl+Enter inside SQL textarea runs the query.
  document.addEventListener("keydown", (evt) => {
    if ((evt.metaKey || evt.ctrlKey) && evt.key === "Enter") {
      const editor = document.getElementById("sql-editor");
      if (editor && document.activeElement === editor) {
        evt.preventDefault();
        closeAutocomplete();
        const form = editor.closest("form");
        if (form) form.requestSubmit();
      }
    }
  });

  // --- Context-aware SQL autocomplete (tables, aliases, columns, keywords) ---
  const SQL_KEYWORDS = [
    "SELECT", "FROM", "WHERE", "GROUP BY", "ORDER BY", "HAVING", "LIMIT",
    "OFFSET", "DISTINCT", "LEFT JOIN", "INNER JOIN", "RIGHT JOIN", "FULL OUTER JOIN",
    "ON", "AND", "OR", "NOT", "IS NULL", "IS NOT NULL", "CASE", "WHEN", "THEN",
    "ELSE", "END", "AS", "WITH", "UNION ALL", "TRY_CAST", "COALESCE", "COUNT(*)",
  ];
  const SIMPLE_IDENT = /^[a-zA-Z_][a-zA-Z0-9_]*$/;
  const acState = { items: [], index: 0, tokenStart: 0, tokenEnd: 0 };

  function formatSQLIdent(name) {
    return SIMPLE_IDENT.test(name) ? name : '"' + name.replace(/"/g, '""') + '"';
  }

  function readSchemaCatalog() {
    const el = document.getElementById("sql-schema-data");
    if (!el || !el.textContent) return { tables: [] };
    try {
      const parsed = JSON.parse(el.textContent);
      return Array.isArray(parsed.tables) ? parsed : { tables: [] };
    } catch (_) {
      return { tables: [] };
    }
  }

  function extractReferencedTables(sql, tables) {
    const byKey = new Map();
    for (const t of tables) {
      byKey.set(t.short_table.toLowerCase(), t);
      byKey.set(t.table_name.toLowerCase(), t);
    }
    const referenced = new Set();
    const aliases = new Map();
    const re = /\b(?:from|join)\s+([a-zA-Z_][\w.]*)(?:\s+(?:as\s+)?([a-zA-Z_]\w*))?/gi;
    let m;
    while ((m = re.exec(sql)) !== null) {
      const refName = m[1].toLowerCase();
      const tbl = byKey.get(refName);
      if (tbl) {
        referenced.add(tbl);
        aliases.set(tbl.table_name.toLowerCase(), tbl);
        aliases.set(tbl.short_table.toLowerCase(), tbl);
        if (m[2]) {
          const alias = m[2].toLowerCase();
          if (!/^(where|on|left|right|inner|outer|full|cross|join|group|order|limit|having|union|set)$/i.test(alias)) {
            aliases.set(alias, tbl);
          }
        }
      }
    }
    return { referenced, aliases };
  }

  function computeCompletions(sql, caret, forceOpen) {
    const before = sql.slice(0, caret);
    const tokenMatch = before.match(/[a-zA-Z0-9_.]*$/);
    const token = tokenMatch ? tokenMatch[0] : "";
    const tokenStart = caret - token.length;
    if (!forceOpen && token.length === 0) return null;

    const catalog = readSchemaCatalog();
    const tables = catalog.tables || [];
    const { referenced, aliases } = extractReferencedTables(sql, tables);
    const out = [];
    const seen = new Set();

    function push(kind, label, insertText, detail, score) {
      const key = kind + ":" + insertText.toLowerCase();
      if (seen.has(key)) return;
      seen.add(key);
      out.push({ kind, label, insertText, detail, score });
    }

    const dotIdx = token.lastIndexOf(".");
    if (dotIdx >= 0) {
      const prefix = token.slice(0, dotIdx);
      const partial = token.slice(dotIdx + 1).toLowerCase();
      const prefixLower = prefix.toLowerCase();

      // Match schema.table
      for (const t of tables) {
        if ((t.schema || "").toLowerCase() === prefixLower) {
          if (!partial || t.table_name.toLowerCase().includes(partial)) {
            const starts = t.table_name.toLowerCase().startsWith(partial) ? 10 : 0;
            push("tbl", t.short_table, t.short_table, t.columns.length + " cols", 100 + starts);
          }
        }
      }

      // Match alias.column or table.column
      const targetTable = aliases.get(prefixLower) ||
        tables.find((t) => t.table_name.toLowerCase() === prefixLower || t.short_table.toLowerCase() === prefixLower);
      if (targetTable) {
        for (const c of targetTable.columns) {
          if (!partial || c.name.toLowerCase().includes(partial)) {
            const starts = c.name.toLowerCase().startsWith(partial) ? 10 : 0;
            const insert = prefix + "." + formatSQLIdent(c.name);
            push("col", c.name, insert, c.type + " · " + targetTable.table_name, 110 + starts);
          }
        }
      }
    } else {
      const partial = token.toLowerCase();
      const beforeToken = before.slice(0, tokenStart).trimEnd();
      const expectsTable = /\b(?:from|join|into|table)$/i.test(beforeToken);

      for (const t of tables) {
        const matchShort = !partial || t.short_table.toLowerCase().includes(partial);
        const matchBare = !partial || t.table_name.toLowerCase().includes(partial);
        if (matchShort || matchBare) {
          const starts = t.table_name.toLowerCase().startsWith(partial) || t.short_table.toLowerCase().startsWith(partial) ? 15 : 0;
          const base = expectsTable ? 120 : 65;
          push("tbl", t.short_table, t.short_table, t.columns.length + " cols", base + starts);
        }
      }

      if (!expectsTable) {
        for (const t of tables) {
          const isRef = referenced.has(t);
          for (const c of t.columns) {
            if (!partial || c.name.toLowerCase().includes(partial)) {
              const starts = c.name.toLowerCase().startsWith(partial) ? 15 : 0;
              const base = isRef ? 100 : 70;
              push("col", c.name, formatSQLIdent(c.name), c.type + " · " + t.table_name, base + starts);
            }
          }
        }
        if (partial.length >= 1) {
          for (const kw of SQL_KEYWORDS) {
            if (kw.toLowerCase().startsWith(partial)) {
              push("kw", kw, kw, "keyword", 40);
            }
          }
        }
      }
    }

    if (out.length === 0) return null;
    out.sort((a, b) => b.score - a.score || a.label.localeCompare(b.label));
    return { items: out.slice(0, 8), tokenStart, tokenEnd: caret };
  }

  function closeAutocomplete() {
    const menu = document.getElementById("sql-autocomplete");
    if (menu) {
      menu.hidden = true;
      menu.replaceChildren();
    }
    acState.items = [];
    acState.index = 0;
  }

  function renderAutocomplete() {
    const menu = document.getElementById("sql-autocomplete");
    if (!menu) return;
    if (acState.items.length === 0) {
      closeAutocomplete();
      return;
    }
    menu.replaceChildren();
    acState.items.forEach((item, idx) => {
      const row = document.createElement("button");
      row.type = "button";
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", idx === acState.index ? "true" : "false");
      row.className = "sql-ac-item";
      row.dataset.acIndex = String(idx);

      const left = document.createElement("span");
      left.className = "sql-ac-left";

      const badge = document.createElement("span");
      badge.className = "sql-ac-badge sql-ac-badge-" + item.kind;
      badge.textContent = item.kind.toUpperCase();

      const label = document.createElement("span");
      label.className = "sql-ac-label";
      label.textContent = item.label;

      const detail = document.createElement("span");
      detail.className = "sql-ac-detail";
      detail.textContent = item.detail;

      left.appendChild(badge);
      left.appendChild(label);
      row.appendChild(left);
      row.appendChild(detail);
      menu.appendChild(row);
    });
    menu.hidden = false;
  }

  function acceptAutocomplete(editor, idx) {
    const item = acState.items[idx];
    if (!editor || !item) return;
    const before = editor.value.slice(0, acState.tokenStart);
    const after = editor.value.slice(acState.tokenEnd);
    editor.value = before + item.insertText + after;
    const nextPos = acState.tokenStart + item.insertText.length;
    editor.focus();
    editor.selectionStart = editor.selectionEnd = nextPos;
    closeAutocomplete();
  }

  function refreshAutocomplete(editor, forceOpen) {
    if (!editor || editor.tagName !== "TEXTAREA") return;
    const caret = editor.selectionStart ?? editor.value.length;
    const result = computeCompletions(editor.value, caret, forceOpen);
    if (!result) {
      closeAutocomplete();
      return;
    }
    acState.items = result.items;
    acState.index = 0;
    acState.tokenStart = result.tokenStart;
    acState.tokenEnd = result.tokenEnd;
    renderAutocomplete();
  }

  document.addEventListener("input", (evt) => {
    if (evt.target && evt.target.id === "sql-editor") {
      refreshAutocomplete(evt.target, false);
    }
  });

  function handleEditorTab(editor, shiftKey) {
    const val = editor.value;
    const start = editor.selectionStart ?? 0;
    const end = editor.selectionEnd ?? 0;
    const indent = "  ";

    if (start === end && !shiftKey) {
      editor.value = val.slice(0, start) + indent + val.slice(end);
      editor.selectionStart = editor.selectionEnd = start + indent.length;
      return;
    }

    const lineStart = val.lastIndexOf("\n", start - 1) + 1;
    const lineEndIdx = val.indexOf("\n", end);
    const blockEnd = lineEndIdx === -1 ? val.length : lineEndIdx;
    const lines = val.slice(lineStart, blockEnd).split("\n");
    let firstDelta = 0;
    let totalDelta = 0;

    const updated = lines.map((line, i) => {
      if (shiftKey) {
        let removed = 0;
        if (line.startsWith(indent)) {
          removed = indent.length;
        } else if (line.startsWith("\t") || line.startsWith(" ")) {
          removed = 1;
        }
        if (i === 0) firstDelta = -removed;
        totalDelta -= removed;
        return line.slice(removed);
      }
      if (i === 0) firstDelta = indent.length;
      totalDelta += indent.length;
      return indent + line;
    });

    editor.value = val.slice(0, lineStart) + updated.join("\n") + val.slice(blockEnd);
    const nextStart = Math.max(lineStart, start + firstDelta);
    const nextEnd = Math.max(nextStart, end + totalDelta);
    editor.selectionStart = nextStart;
    editor.selectionEnd = nextEnd;
  }

  function handleEditorEnter(editor) {
    const val = editor.value;
    const start = editor.selectionStart ?? 0;
    const end = editor.selectionEnd ?? 0;
    const lineStart = val.lastIndexOf("\n", start - 1) + 1;
    const lineBeforeCaret = val.slice(lineStart, start);
    const leadingMatch = lineBeforeCaret.match(/^[ \t]*/);
    const currentIndent = leadingMatch ? leadingMatch[0] : "";
    const trimmed = lineBeforeCaret.trim();

    // Automatically indent column names after SELECT / SELECT DISTINCT.
    let nextIndent = currentIndent;
    if (/^select(\s+distinct)?$/i.test(trimmed)) {
      nextIndent = currentIndent + "  ";
    }

    const insertion = "\n" + nextIndent;
    editor.value = val.slice(0, start) + insertion + val.slice(end);
    editor.selectionStart = editor.selectionEnd = start + insertion.length;
  }

  document.addEventListener("keydown", (evt) => {
    const editor = evt.target && evt.target.id === "sql-editor" ? evt.target : null;
    if (!editor) return;

    if (evt.ctrlKey && evt.code === "Space") {
      evt.preventDefault();
      refreshAutocomplete(editor, true);
      return;
    }

    if (acState.items.length > 0) {
      if (evt.key === "ArrowDown") {
        evt.preventDefault();
        acState.index = (acState.index + 1) % acState.items.length;
        renderAutocomplete();
      } else if (evt.key === "ArrowUp") {
        evt.preventDefault();
        acState.index = (acState.index - 1 + acState.items.length) % acState.items.length;
        renderAutocomplete();
      } else if (evt.key === "Tab" || (evt.key === "Enter" && !evt.metaKey && !evt.ctrlKey)) {
        evt.preventDefault();
        acceptAutocomplete(editor, acState.index);
      } else if (evt.key === "Escape") {
        evt.preventDefault();
        closeAutocomplete();
      }
      return;
    }

    // No autocomplete open: support Tab/Shift+Tab indentation and Enter auto-indent after SELECT.
    if (evt.key === "Tab") {
      evt.preventDefault();
      handleEditorTab(editor, evt.shiftKey);
    } else if (evt.key === "Enter" && !evt.metaKey && !evt.ctrlKey) {
      evt.preventDefault();
      handleEditorEnter(editor);
    }
  });

  document.addEventListener("mousedown", (evt) => {
    const opt = evt.target.closest("[data-ac-index]");
    if (opt) {
      evt.preventDefault();
      const editor = document.getElementById("sql-editor");
      acceptAutocomplete(editor, Number(opt.dataset.acIndex));
      return;
    }
    if (!evt.target.closest("#sql-autocomplete") && evt.target.id !== "sql-editor") {
      closeAutocomplete();
    }
  });

  // Sequential 8 MiB chunked uploads for the dataset import modal (zero inner HTML property access).
  const DEFAULT_UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024;

  function showImportErrorBanner(message) {
    const body = document.getElementById("import-dialog-body");
    if (!body || !message) return;
    const existing = body.querySelector("[data-upload-error]");
    if (existing) existing.remove();
    const banner = document.createElement("div");
    banner.setAttribute("role", "alert");
    banner.setAttribute("data-upload-error", "true");
    banner.className =
      "mb-3 px-3 py-2 rounded-md border border-red-500/40 bg-panel text-xs text-danger";
    banner.textContent = message;
    body.prepend(banner);
  }

  async function readJSONErrorMessage(resp, fallback) {
    try {
      const data = await resp.json();
      if (data && typeof data.error === "string" && data.error) {
        return data.error;
      }
    } catch (_) {
      return fallback;
    }
    return fallback;
  }

  async function uploadFileInChunks(file, token, spinner) {
    const initResp = await fetch("/datasets/upload/init", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": token,
      },
      body: JSON.stringify({ filename: file.name, size: file.size }),
    });
    if (!initResp.ok) {
      throw new Error(
        await readJSONErrorMessage(initResp, "Upload init failed (HTTP " + initResp.status + ").")
      );
    }
    const initData = await initResp.json();
    const uploadId = initData && initData.upload_id;
    const chunkSize =
      initData && initData.chunk_size > 0 ? initData.chunk_size : DEFAULT_UPLOAD_CHUNK_BYTES;
    if (!uploadId) {
      throw new Error("Server did not return an upload ID.");
    }

    const totalMiB = (file.size / (1024 * 1024)).toFixed(1);
    let offset = 0;
    while (offset < file.size) {
      const end = Math.min(offset + chunkSize, file.size);
      if (spinner) {
        const doneMiB = (end / (1024 * 1024)).toFixed(1);
        spinner.textContent = "Uploading " + file.name + " (" + doneMiB + " / " + totalMiB + " MiB)…";
      }
      const chunkResp = await fetch("/datasets/upload/" + encodeURIComponent(uploadId) + "/chunk", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/octet-stream",
          "X-Chunk-Offset": String(offset),
          "X-CSRF-Token": token,
        },
        body: file.slice(offset, end),
      });
      if (!chunkResp.ok) {
        throw new Error(
          await readJSONErrorMessage(chunkResp, "Chunk upload failed (HTTP " + chunkResp.status + ").")
        );
      }
      offset = end;
    }
    return uploadId;
  }

  document.addEventListener(
    "change",
    async (evt) => {
      const input = evt.target;
      if (!input || !input.matches || !input.matches('#import-dialog input[type="file"][name="files"]')) {
        return;
      }
      if (!input.files || input.files.length === 0) return;

      evt.preventDefault();
      evt.stopImmediatePropagation();

      const files = Array.from(input.files);
      const token = csrfMeta ? csrfMeta.content : "";
      const form = input.closest("form");
      const spinner = document.getElementById("stage-spinner");
      const origSpinnerText = spinner ? spinner.textContent : "";
      let swappedServerHTML = false;

      if (form) form.classList.add("htmx-request");
      input.disabled = true;

      try {
        const uploadIds = [];
        for (const file of files) {
          const id = await uploadFileInChunks(file, token, spinner);
          uploadIds.push(id);
        }
        if (spinner) {
          spinner.textContent = "Analyzing file schema with Datagrunt…";
        }
        const completeResp = await fetch("/datasets/upload/complete", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": token,
          },
          body: JSON.stringify({ upload_ids: uploadIds }),
        });
        const ct = completeResp.headers.get("Content-Type") || "";
        const html = await completeResp.text();
        if (completeResp.ok) {
          htmx.swap("#import-dialog-body", html, { swapStyle: "innerHTML" });
          swappedServerHTML = true;
        } else if (ct.includes("text/html")) {
          htmx.swap("#import-dialog-body", html, { swapStyle: "innerHTML" });
          swappedServerHTML = true;
          showToast("Upload validation failed.", "error");
        } else {
          throw new Error("Upload completion failed (HTTP " + completeResp.status + ").");
        }
      } catch (err) {
        const msg = err && err.message ? err.message : "Upload failed.";
        showToast(msg, "error");
        if (!swappedServerHTML) {
          showImportErrorBanner(msg);
        }
      } finally {
        if (spinner) spinner.textContent = origSpinnerText;
        if (form) form.classList.remove("htmx-request");
        input.disabled = false;
        input.value = "";
      }
    },
    true
  );

  // Drag-and-drop highlight on import dropzone.
  document.addEventListener("dragover", (evt) => {
    const zone = evt.target.closest("[data-dropzone]");
    if (!zone) return;
    evt.preventDefault();
    zone.classList.add("drop-active");
  });

  document.addEventListener("dragleave", (evt) => {
    const zone = evt.target.closest("[data-dropzone]");
    if (!zone) return;
    zone.classList.remove("drop-active");
  });

  document.addEventListener("drop", (evt) => {
    const zone = evt.target.closest("[data-dropzone]");
    if (!zone) return;
    evt.preventDefault();
    zone.classList.remove("drop-active");
    const input = zone.querySelector('input[type="file"]');
    if (input && evt.dataTransfer && evt.dataTransfer.files.length > 0) {
      input.files = evt.dataTransfer.files;
      input.dispatchEvent(new Event("change", { bubbles: true }));
    }
  });
})();
