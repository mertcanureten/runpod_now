/* runpod_now · Production Frontend Controller (macOS & Windows) */
(function () {
  "use strict";

  const state = {
    route: "library",
    searchQuery: "",
    libraryFilter: "all",
    gpuTab: "budget",
    gpuSort: "price",
    launchAppTarget: "Steam",
    overview: null,
    gpus: [],
    gpusLoaded: false,
    presetTouched: false
  };

  const renderCache = {};
  let overviewInFlight = false;
  let pollTimerId = null;

  function shouldRender(key, signature) {
    if (renderCache[key] === signature) return false;
    renderCache[key] = signature;
    return true;
  }

  const ROUTE_HEADERS = {
    library: {
      title: "Oyun Kütüphanesi",
      sub: "Son kaydınız otomatik yüklenir · Geçici NVMe disk modu ($0/ay sabit depolama)",
      actionsId: "headerActionsLibrary"
    },
    rig: {
      title: "Rig ve Yayın Kontrolü",
      sub: "Avrupa GPU sunucusu tahsisi, Ludusavi + Steam Cloud kayıt senkronizasyonu ve Moonlight bağlantısı.",
      actionsId: "headerActionsRig"
    },
    gpus: {
      title: "GPU Marketi",
      sub: "RunPod üzerinden gerçek zamanlı ekran kartı stokları ve saatlik kiralama maliyetleri.",
      actionsId: "headerActionsGpus"
    },
    saves: {
      title: "Save Kasası ve Maliyet",
      sub: "SHA-256 doğrulamalı yerel kayıt geçmişi, geri dönüş noktaları ve oturum harcama analizi.",
      actionsId: "headerActionsSaves"
    },
    settings: {
      title: "Ayarlar",
      sub: "Bulut sağlayıcı kimliği, geçici disk kapasitesi, yayın kalitesi ve otomatik kapanma kuralları.",
      actionsId: "headerActionsSettings"
    }
  };
  const PIPELINE_STEPS = [
    { id: "gpu", title: "GPU Seçimi", stages: ["gpu_select"] },
    { id: "pod", title: "Ephemeral Pod", stages: ["pod_deploy", "network_wait"] },
    { id: "ssh", title: "SSH Tüneli", stages: ["ssh_connect"] },
    { id: "save", title: "Save Senkronu", stages: ["save_hydrate", "save_backup"] },
    { id: "stream", title: "Moonlight Yayını", stages: ["streaming"] }
  ];

  const STAGE_ORDER = [
    "idle",
    "gpu_select",
    "pod_deploy",
    "network_wait",
    "ssh_connect",
    "save_hydrate",
    "streaming",
    "save_backup",
    "terminating"
  ];

  function esc(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function twoDigit(num) {
    const n = Math.max(0, Math.floor(num));
    return n < 10 ? "0" + String(n) : String(n);
  }

  function formatHMS(totalSeconds) {
    const s = Math.max(0, Math.floor(totalSeconds));
    const hrs = Math.floor(s / 3600);
    const mins = Math.floor((s % 3600) / 60);
    const secs = s % 60;
    return twoDigit(hrs) + ":" + twoDigit(mins) + ":" + twoDigit(secs);
  }

  function askConfirm(opts) {
    return new Promise(function (resolve) {
      const dlg = document.getElementById("confirmDialog");
      if (!dlg || typeof dlg.showModal !== "function") {
        resolve(true);
        return;
      }
      document.getElementById("confirmDialogTitle").textContent = opts.title || "İşlemi Onayla";
      document.getElementById("confirmDialogBody").textContent = opts.message || "";
      const btnOk = document.getElementById("btnConfirmAccept");
      const btnCancel = document.getElementById("btnConfirmCancel");
      btnOk.textContent = opts.confirmLabel || "Onayla";
      btnOk.className = opts.danger ? "btn btn-danger" : "btn btn-primary";

      function finish(accepted) {
        btnOk.removeEventListener("click", onOk);
        btnCancel.removeEventListener("click", onCancel);
        dlg.removeEventListener("cancel", onCancel);
        if (dlg.open) dlg.close();
        resolve(accepted);
      }
      function onOk() { finish(true); }
      function onCancel() { finish(false); }

      btnOk.addEventListener("click", onOk);
      btnCancel.addEventListener("click", onCancel);
      dlg.addEventListener("cancel", onCancel);
      dlg.showModal();
    });
  }

  function copyToClipboard(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).catch(function () {});
      return;
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); } catch (_e) {}
    document.body.removeChild(ta);
  }

  function showToast(message) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = message;
    el.style.display = "block";
    clearTimeout(window._rnToastTimer);
    window._rnToastTimer = setTimeout(function () {
      el.style.display = "none";
    }, 3400);
  }

  async function api(path, method, body) {
    const upperMethod = (method || "GET").toUpperCase();
    const opts = { method: upperMethod, headers: {} };
    if (upperMethod === "POST") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body !== undefined && body !== null ? body : {});
    } else if (body !== undefined && body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const payload = await resp.json();
    if (!resp.ok) {
      throw new Error(payload.error || payload.message || ("HTTP " + resp.status));
    }
    return payload;
  }

  function currentStreamPreset() {
    const sel = document.getElementById("globalStreamPreset");
    const raw = (sel && sel.value) ? sel.value : "1920x1080@60";
    const parts = raw.split("@");
    const dims = parts[0].split("x");
    return {
      width: Number(dims[0]) || 1920,
      height: Number(dims[1]) || 1080,
      fps: Number(parts[1]) || 60
    };
  }

  /* ---------- Authored Geometric SVG Cover Fallback ---------- */
  function buildCoverDataUri(game) {
    const seed = Number(game.accent_seed || 1);
    const initials = String(game.title || "RN")
      .split(/\s+/)
      .slice(0, 2)
      .map(function (w) { return w.charAt(0).toUpperCase(); })
      .join("");
    const xShift = 40 + (seed * 37) % 180;
    const yShift = 20 + (seed * 29) % 90;
    const subTag = game.steam_app_id ? ("APP " + game.steam_app_id) : game.moonlight_app.toUpperCase();
    const svg =
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 460 215">' +
      '<rect width="460" height="215" fill="#141414"/>' +
      '<polygon points="0,215 ' + xShift + ',0 460,0 460,215" fill="#1b1b1b"/>' +
      '<circle cx="' + (340 - (seed * 19) % 80) + '" cy="' + (yShift + 45) + '" r="84" fill="none" stroke="#2a2a2a" stroke-width="1.5"/>' +
      '<line x1="36" y1="176" x2="124" y2="176" stroke="#c6f24e" stroke-width="2"/>' +
      '<text x="36" y="96" fill="#ffffff" font-family="Inter,system-ui,-apple-system,sans-serif" font-size="36" font-weight="600" letter-spacing="-1">' + esc(initials) + "</text>" +
      '<text x="36" y="160" fill="#949494" font-family="Inter,system-ui,-apple-system,sans-serif" font-size="12" font-weight="500">' + esc(subTag) + "</text>" +
      "</svg>";
    return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
  }

  /* ---------- Route Navigation ---------- */
  function closeAllCustomSelects(exceptWrap) {
    document.querySelectorAll(".rn-select.is-open").forEach(function (wrap) {
      if (exceptWrap && wrap === exceptWrap) return;
      wrap.classList.remove("is-open");
      const trig = wrap.querySelector(".rn-select-trigger");
      if (trig) {
        trig.setAttribute("aria-expanded", "false");
        trig.removeAttribute("aria-activedescendant");
      }
      wrap.querySelectorAll(".rn-select-option.is-active").forEach(function (o) {
        o.classList.remove("is-active");
      });
    });
  }

  function splitOptionText(rawText) {
    const clean = String(rawText || "").trim();
    const match = clean.match(/^(.+?)\s*\(([^()]+)\)$/);
    if (match) {
      return { main: match[1].trim(), sub: match[2].trim() };
    }
    return { main: clean, sub: "" };
  }

  function enhanceSelect(selectEl) {
    if (!selectEl || selectEl.dataset.rnEnhanced === "1") return;
    selectEl.dataset.rnEnhanced = "1";

    const isPill = selectEl.classList.contains("preset-select");
    const uid = selectEl.id || ("rn-sel-" + Math.random().toString(36).slice(2, 8));
    const menuId = uid + "-listbox";

    const wrap = document.createElement("div");
    wrap.className = "rn-select " + (isPill ? "rn-select--pill" : "rn-select--field");

    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "rn-select-trigger";
    trigger.id = uid + "-trigger";
    trigger.setAttribute("role", "combobox");
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", menuId);

    const linkedLabel = selectEl.id
      ? document.querySelector('label[for="' + selectEl.id + '"]')
      : null;
    if (linkedLabel) {
      if (!linkedLabel.id) linkedLabel.id = uid + "-label";
      trigger.setAttribute("aria-labelledby", linkedLabel.id + " " + trigger.id);
      linkedLabel.addEventListener("click", function (ev) {
        ev.preventDefault();
        trigger.focus();
      });
    } else if (selectEl.getAttribute("title")) {
      trigger.setAttribute("aria-label", selectEl.getAttribute("title"));
    }

    const triggerText = document.createElement("span");
    triggerText.className = "rn-select-trigger-text";
    const triggerMain = document.createElement("span");
    triggerMain.className = "rn-select-label";
    const triggerSub = document.createElement("span");
    triggerSub.className = "rn-select-sub";
    triggerText.appendChild(triggerMain);
    triggerText.appendChild(triggerSub);

    const chevron = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    chevron.setAttribute("viewBox", "0 0 24 24");
    chevron.setAttribute("fill", "none");
    chevron.setAttribute("stroke", "currentColor");
    chevron.setAttribute("stroke-width", "1.8");
    chevron.setAttribute("stroke-linecap", "round");
    chevron.setAttribute("stroke-linejoin", "round");
    chevron.setAttribute("aria-hidden", "true");
    chevron.setAttribute("class", "rn-select-chevron");
    const chevPath = document.createElementNS("http://www.w3.org/2000/svg", "path");
    chevPath.setAttribute("d", "M6 9l6 6 6-6");
    chevron.appendChild(chevPath);

    trigger.appendChild(triggerText);
    trigger.appendChild(chevron);

    const menu = document.createElement("div");
    menu.className = "rn-select-menu";
    menu.id = menuId;
    menu.setAttribute("role", "listbox");
    if (linkedLabel) {
      menu.setAttribute("aria-labelledby", linkedLabel.id);
    }

    selectEl.parentNode.insertBefore(wrap, selectEl);
    wrap.appendChild(selectEl);
    wrap.appendChild(trigger);
    wrap.appendChild(menu);

    selectEl.classList.add("rn-select-native");
    selectEl.setAttribute("tabindex", "-1");
    selectEl.setAttribute("aria-hidden", "true");

    let activeIndex = -1;
    let optionButtons = [];

    function setActive(idx, shouldScroll) {
      if (!optionButtons.length) {
        activeIndex = -1;
        trigger.removeAttribute("aria-activedescendant");
        return;
      }
      const bounded = Math.max(0, Math.min(optionButtons.length - 1, idx));
      activeIndex = bounded;
      optionButtons.forEach(function (btn, i) {
        btn.classList.toggle("is-active", i === bounded);
      });
      const currentBtn = optionButtons[bounded];
      trigger.setAttribute("aria-activedescendant", currentBtn.id);
      if (shouldScroll && currentBtn.scrollIntoView) {
        currentBtn.scrollIntoView({ block: "nearest" });
      }
    }

    function openMenu() {
      closeAllCustomSelects(wrap);
      syncUI();
      wrap.classList.add("is-open");
      trigger.setAttribute("aria-expanded", "true");
      const selIdx = selectEl.selectedIndex >= 0 ? selectEl.selectedIndex : 0;
      setActive(selIdx, true);
    }

    function closeMenu(returnFocus) {
      if (!wrap.classList.contains("is-open")) return;
      wrap.classList.remove("is-open");
      trigger.setAttribute("aria-expanded", "false");
      trigger.removeAttribute("aria-activedescendant");
      optionButtons.forEach(function (btn) { btn.classList.remove("is-active"); });
      if (returnFocus) trigger.focus();
    }

    function commitIndex(idx) {
      const opt = selectEl.options[idx];
      if (!opt || opt.disabled) return;
      const changed = selectEl.selectedIndex !== idx;
      selectEl.selectedIndex = idx;
      syncUI();
      closeMenu(true);
      if (changed) {
        selectEl.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }

    let lastUiSig = "";

    function syncUI() {
      const opts = Array.prototype.slice.call(selectEl.options);
      const nextSig = String(selectEl.selectedIndex) + "::" + opts.map(function (opt) {
        return opt.value + "|" + opt.textContent + "|" + (opt.disabled ? "1" : "0");
      }).join("||");
      if (nextSig === lastUiSig) return;
      lastUiSig = nextSig;

      const selectedOpt = opts[selectEl.selectedIndex] || opts[0];
      if (selectedOpt) {
        const parts = splitOptionText(selectedOpt.textContent);
        triggerMain.textContent = parts.main;
        triggerSub.textContent = (!isPill && parts.sub) ? ("· " + parts.sub) : "";
        triggerSub.style.display = (!isPill && parts.sub) ? "inline" : "none";
        trigger.title = selectedOpt.textContent.trim();
      } else {
        triggerMain.textContent = "";
        triggerSub.textContent = "";
        triggerSub.style.display = "none";
      }

      menu.innerHTML = "";
      optionButtons = opts.map(function (opt, idx) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "rn-select-option";
        btn.id = uid + "-opt-" + idx;
        btn.setAttribute("role", "option");
        btn.setAttribute("tabindex", "-1");
        const isSelected = idx === selectEl.selectedIndex;
        btn.setAttribute("aria-selected", isSelected ? "true" : "false");
        if (opt.disabled) btn.disabled = true;

        const copyWrap = document.createElement("span");
        copyWrap.className = "rn-select-option-copy";
        const parts = splitOptionText(opt.textContent);
        const mainSpan = document.createElement("span");
        mainSpan.className = "rn-select-opt-main";
        mainSpan.textContent = parts.main;
        copyWrap.appendChild(mainSpan);
        if (parts.sub) {
          const subSpan = document.createElement("span");
          subSpan.className = "rn-select-opt-sub";
          subSpan.textContent = parts.sub;
          copyWrap.appendChild(subSpan);
        }

        const checkSvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        checkSvg.setAttribute("viewBox", "0 0 24 24");
        checkSvg.setAttribute("fill", "none");
        checkSvg.setAttribute("stroke", "currentColor");
        checkSvg.setAttribute("stroke-width", "2.2");
        checkSvg.setAttribute("stroke-linecap", "round");
        checkSvg.setAttribute("stroke-linejoin", "round");
        checkSvg.setAttribute("aria-hidden", "true");
        checkSvg.setAttribute("class", "rn-select-check");
        const checkPath = document.createElementNS("http://www.w3.org/2000/svg", "path");
        checkPath.setAttribute("d", "M5 13l4 4L19 7");
        checkSvg.appendChild(checkPath);

        btn.appendChild(copyWrap);
        btn.appendChild(checkSvg);

        btn.addEventListener("mouseenter", function () { setActive(idx, false); });
        btn.addEventListener("click", function () { commitIndex(idx); });
        menu.appendChild(btn);
        return btn;
      });
    }

    trigger.addEventListener("click", function () {
      if (wrap.classList.contains("is-open")) {
        closeMenu(false);
      } else {
        openMenu();
      }
    });

    function onKeyDown(ev) {
      const isOpen = wrap.classList.contains("is-open");
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        if (!isOpen) {
          openMenu();
        } else {
          setActive(activeIndex + 1, true);
        }
      } else if (ev.key === "ArrowUp") {
        ev.preventDefault();
        if (!isOpen) {
          openMenu();
        } else {
          setActive(activeIndex - 1, true);
        }
      } else if (ev.key === "Home" && isOpen) {
        ev.preventDefault();
        setActive(0, true);
      } else if (ev.key === "End" && isOpen) {
        ev.preventDefault();
        setActive(optionButtons.length - 1, true);
      } else if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        if (!isOpen) {
          openMenu();
        } else if (activeIndex >= 0) {
          commitIndex(activeIndex);
        }
      } else if (ev.key === "Escape" && isOpen) {
        ev.preventDefault();
        ev.stopPropagation();
        closeMenu(true);
      } else if (ev.key === "Tab" && isOpen) {
        closeMenu(false);
      }
    }

    trigger.addEventListener("keydown", onKeyDown);
    menu.addEventListener("keydown", onKeyDown);
    selectEl.addEventListener("change", syncUI);

    if (selectEl.form) {
      selectEl.form.addEventListener("reset", function () {
        setTimeout(syncUI, 0);
      });
    }

    // Intercept programmatic `selectEl.value = "..."` writes so custom UI always stays in sync
    const valueDesc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value");
    if (valueDesc && valueDesc.get && valueDesc.set) {
      Object.defineProperty(selectEl, "value", {
        configurable: true,
        get: function () { return valueDesc.get.call(this); },
        set: function (val) {
          if (valueDesc.get.call(this) === String(val)) return;
          valueDesc.set.call(this, val);
          syncUI();
        }
      });
    }

    // Rebuild menu automatically when <option> children are dynamically populated
    if (typeof MutationObserver === "function") {
      const obs = new MutationObserver(function () { syncUI(); });
      obs.observe(selectEl, { childList: true, subtree: true, characterData: true });
    }

    syncUI();
  }

  function initCustomSelects() {
    document.querySelectorAll("select").forEach(enhanceSelect);
    document.addEventListener("pointerdown", function (ev) {
      if (!ev.target.closest(".rn-select")) {
        closeAllCustomSelects(null);
      }
    });
    window.addEventListener("resize", function () { closeAllCustomSelects(null); });
    window.addEventListener("blur", function () { closeAllCustomSelects(null); });
  }

  function setRoute(route, pushHash) {
    closeAllCustomSelects(null);
    const valid = ["library", "rig", "gpus", "saves", "settings"];
    const next = valid.indexOf(route) >= 0 ? route : "library";
    state.route = next;

    document.querySelectorAll(".view-pane").forEach(function (pane) {
      pane.classList.toggle("active", pane.id === "view-" + next);
    });
    document.querySelectorAll(".nav-link").forEach(function (btn) {
      if (btn.dataset.route === next) {
        btn.setAttribute("aria-current", "page");
      } else {
        btn.removeAttribute("aria-current");
      }
    });

    const meta = ROUTE_HEADERS[next] || ROUTE_HEADERS.library;
    document.getElementById("screenHeading").textContent = meta.title;
    document.getElementById("screenSubline").textContent = meta.sub;
    ["headerActionsLibrary", "headerActionsRig", "headerActionsGpus", "headerActionsSaves", "headerActionsSettings"].forEach(function (id) {
      const el = document.getElementById(id);
      if (el) el.style.display = id === meta.actionsId ? "flex" : "none";
    });

    document.getElementById("appSidebar").classList.remove("open");
    if (pushHash !== false && window.location.hash !== "#" + next) {
      history.replaceState(null, "", "#" + next);
    }

    if (next === "gpus" && !state.gpusLoaded) {
      loadGpus();
    }
    if (next === "settings") {
      loadSettingsForm();
    }
    renderAll();
  }

  /* ---------- Pipeline Step Computation ---------- */
  function buildPipelineHtml(stage, hasError) {
    const stageIdx = STAGE_ORDER.indexOf(stage);
    return PIPELINE_STEPS.map(function (step) {
      let cls = "pending";
      let label = "Bekliyor";

      if (stage === "streaming") {
        cls = step.id === "stream" ? "current" : "done";
        label = step.id === "stream" ? "Aktif yayın" : "Tamamlandı";
      } else if (stage === "terminating" || stage === "save_backup") {
        if (step.id === "save") {
          cls = "current";
          label = stage === "save_backup" ? "Yedekleniyor" : "Tamamlandı";
        } else if (step.id === "stream" && stage === "terminating") {
          cls = "current";
          label = "Kapatılıyor";
        } else {
          cls = "done";
          label = "Tamamlandı";
        }
      } else if (stageIdx > 0) {
        const stepMaxIdx = Math.max.apply(
          null,
          step.stages.map(function (s) { return STAGE_ORDER.indexOf(s); })
        );
        const isCurrent = step.stages.indexOf(stage) >= 0;
        if (isCurrent) {
          cls = hasError ? "error" : "current";
          label = hasError ? "Hata oluştu" : "İşleniyor";
        } else if (stageIdx > stepMaxIdx) {
          cls = "done";
          label = "Tamamlandı";
        }
      }

      return (
        '<div class="stage-step ' + cls + '"' + (cls === "current" ? ' aria-current="step"' : "") + ">" +
          '<div class="stage-head"><span>' + esc(step.title) + "</span></div>" +
          '<span class="stage-state">' + esc(label) + "</span>" +
        "</div>"
      );
    }).join("");
  }

  /* ---------- Readiness & Dock ---------- */
  function renderBootstrapAndOnboarding(data) {
    const boot = data.bootstrap || {};
    const env = data.environment;
    const bootBanner = document.getElementById("bootstrapBanner");
    const retryBtn = document.getElementById("btnRetryBootstrap");
    const trackEl = document.getElementById("bootstrapTrack");
    if (boot.running) {
      bootBanner.style.display = "grid";
      if (retryBtn) retryBtn.style.display = "none";
      if (trackEl) trackEl.style.display = "block";
      const pct = Math.max(5, Math.min(100, Number(boot.percent || 10)));
      document.getElementById("bootstrapText").textContent = boot.message || "Bileşenler uygulama içine kuruluyor...";
      document.getElementById("bootstrapPct").textContent = pct + "%";
      document.getElementById("bootstrapFill").style.width = pct + "%";
    } else if (boot.error || !env.has_moonlight) {
      bootBanner.style.display = "grid";
      if (retryBtn) retryBtn.style.display = "inline-flex";
      if (trackEl) trackEl.style.display = "none";
      document.getElementById("bootstrapText").textContent = boot.error
        ? ("Moonlight kurulum uyarısı: " + boot.error)
        : "Moonlight yayın motoru henüz kurulu değil.";
      document.getElementById("bootstrapPct").textContent = "";
    } else {
      bootBanner.style.display = "none";
    }

    const obCard = document.getElementById("onboardingCard");
    if (!env.has_api_key || !env.docker_image_ready) {
      obCard.style.display = "block";
      const imgField = document.getElementById("onboardDockerImage");
      if (!imgField.dataset.touched && env.docker_image && env.docker_image_ready) {
        imgField.value = env.docker_image;
      }
    } else {
      obCard.style.display = "none";
    }
  }

  function formatBalance(val) {
    if (val === null || val === undefined || isNaN(Number(val))) return "—";
    return "$" + Number(val).toFixed(2);
  }

  function renderReadiness(env, boot, account) {
    const mlBusy = boot && boot.running;
    const checks = [
      { label: "RunPod API", ok: env.has_api_key, focusId: "cfgApiKey" },
      { label: "Docker İmajı", ok: env.docker_image_ready, focusId: "cfgDockerImage" },
      { label: "Gömülü SSH", ok: env.has_ssh_key, focusId: "cfgApiKey" },
      { label: mlBusy ? "Moonlight Kuruluyor" : "Gömülü Moonlight", ok: env.has_moonlight, focusId: "cfgBitrate" }
    ];
    const balVal = account ? account.balance_usd : null;
    const balText = formatBalance(balVal);
    const balDot = (balVal != null && Number(balVal) < 1.0) ? "warn" : (balVal != null ? "ok" : "warn");
    const sig = checks.map(function (c) { return c.label + ":" + (c.ok ? 1 : 0); }).join("|") +
      "|bal:" + (env.has_api_key ? balText : "off");
    if (!shouldRender("readiness", sig)) return;
    const strip = document.getElementById("readinessStrip");
    let html = checks.map(function (c) {
      const dotCls = c.ok ? "ok" : "warn";
      const stateWord = c.ok ? "Hazır" : "Ayarla";
      return (
        '<button type="button" class="ready-chip" data-focus-setting="' + c.focusId + '" title="' + esc(c.label + ": " + stateWord) + '">' +
          '<span class="status-dot ' + dotCls + '" aria-hidden="true"></span>' +
          "<span>" + esc(c.label) + "</span>" +
        "</button>"
      );
    }).join("");
    if (env.has_api_key) {
      html +=
        '<button type="button" class="ready-chip num" data-action="refresh-balance" title="RunPod bakiyesini yenilemek için tıklayın">' +
          '<span class="status-dot ' + balDot + '" aria-hidden="true"></span>' +
          "<span>Bakiye: " + esc(balText) + "</span>" +
        "</button>";
    }
    strip.innerHTML = html;
  }

  function renderAccountMetrics(account) {
    const balVal = account ? account.balance_usd : null;
    const spendVal = (account && account.current_spend_per_hr != null) ? Number(account.current_spend_per_hr) : 0;
    const balText = formatBalance(balVal);
    const spendText = "Anlık harcama: $" + spendVal.toFixed(3) + "/saat";
    const kBal = document.getElementById("kpiAccountBalance");
    const kSpend = document.getElementById("kpiAccountSpend");
    const cfgBal = document.getElementById("cfgBalanceMeta");
    if (kBal) kBal.textContent = balText;
    if (kSpend) kSpend.textContent = spendText;
    if (cfgBal) cfgBal.textContent = balVal != null ? (balText + " USD") : "—";
  }

  function renderDock(data) {
    const active = data.active_session;
    const job = data.job;
    const dockTitle = document.getElementById("dockTitle");
    const dockBadge = document.getElementById("dockBadge");
    const dockActions = document.getElementById("dockActions");
    const liveDot = document.getElementById("navLiveDot");

    const dockSig = active
      ? ("active:" + active.pod_id + ":" + (active.gpu_name || ""))
      : (job.running ? ("job:" + (job.active_game_title || "")) : "idle");

    if (shouldRender("dock", dockSig)) {
      if (active) {
        liveDot.style.display = "inline-block";
        dockTitle.textContent = active.gpu_name || "Aktif GPU";
        dockBadge.className = "pill pos";
        dockBadge.textContent = "Yayında";
        dockActions.innerHTML =
          '<button type="button" class="btn btn-primary" data-action="dock-moonlight">Oyna</button>' +
          '<button type="button" class="btn btn-danger" data-action="dock-stop">Kapat</button>';
      } else if (job.running) {
        liveDot.style.display = "inline-block";
        dockTitle.textContent = job.active_game_title || "Rig Kuruluyor";
        dockBadge.className = "pill warn";
        dockBadge.textContent = "İşlemde";
        document.getElementById("dockTimer").textContent = "00:00:00";
        document.getElementById("dockCost").textContent = "$0.0000";
        dockActions.innerHTML =
          '<button type="button" class="btn" data-action="dock-view-rig">Günlüğü Gör</button>';
      } else {
        liveDot.style.display = "none";
        dockTitle.textContent = "Sunucu Kapalı";
        dockBadge.className = "pill";
        dockBadge.textContent = "$0/saat";
        document.getElementById("dockTimer").textContent = "00:00:00";
        document.getElementById("dockCost").textContent = "$0.0000";
        dockActions.innerHTML =
          '<button type="button" class="btn btn-primary" data-action="dock-start">Rig Başlat</button>';
      }
    }
    if (active) {
      updateLiveTickers();
    }
    renderGameStatus(active);
  }

  const STEAM_STAGE_BADGES = {
    starting_steam: ["warn", "Steam açılıyor"],
    awaiting_login: ["warn", "Giriş bekleniyor"],
    queued: ["warn", "Sırada"],
    downloading: ["warn", "İndiriliyor"],
    launching: ["warn", "Başlatılıyor"],
    running: ["pos", "Oynanıyor"],
    ready: ["pos", "Yayında"],
    exited: ["", "Oyun kapandı"],
    stopped: ["", "Steam kapalı"],
    error: ["neg", "Hata"]
  };

  function formatEta(seconds) {
    if (seconds == null) return "";
    if (seconds < 90) return "1 dk";
    const minutes = Math.round(seconds / 60);
    return minutes < 60 ? (minutes + " dk") : (Math.floor(minutes / 60) + " sa " + (minutes % 60) + " dk");
  }

  function renderGameStatus(active) {
    const box = document.getElementById("dockGame");
    const game = active && active.game;
    const latency = active && active.latency_ms != null ? ("Gecikme " + Math.round(active.latency_ms) + " ms") : "";
    if (active) {
      const badge = (game && STEAM_STAGE_BADGES[game.stage]) || ["pos", "Yayında"];
      const el = document.getElementById("dockBadge");
      el.className = "pill" + (badge[0] ? " " + badge[0] : "");
      el.textContent = badge[1];
    }
    box.hidden = !game && !latency;
    if (box.hidden) return;

    const downloading = Boolean(game && game.stage === "downloading");
    const title = game && game.title ? (game.title + ": ") : "";
    document.getElementById("dockGameMessage").textContent = game ? (title + (game.message || "")) : "";

    const bar = document.getElementById("dockGameProgress");
    bar.hidden = !downloading;
    if (downloading && game.percent != null) {
      bar.value = game.percent;
    } else {
      bar.removeAttribute("value");
    }

    const details = [];
    if (downloading) {
      if (game.percent != null) details.push("%" + Math.floor(game.percent));
      if (game.bytes_total) details.push((game.bytes_total / 1e9).toFixed(1) + " GB");
      if (game.speed_bps) details.push((game.speed_bps / 1e6).toFixed(0) + " MB/sn");
      if (game.eta_sec != null) details.push("kalan " + formatEta(game.eta_sec));
    }
    if (latency) details.push(latency);
    document.getElementById("dockGameDetail").textContent = details.join(" · ");
  }

  function updateLiveTickers() {
    if (!state.overview || !state.overview.active_session) return;
    const sess = state.overview.active_session;
    const startedMs = Date.parse(sess.started_at);
    if (isNaN(startedMs)) return;
    const elapsedSec = Math.max(0, (Date.now() - startedMs) / 1000);
    const hms = formatHMS(elapsedSec);
    const costStr = "$" + ((elapsedSec / 3600) * (sess.hourly_price_usd || 0)).toFixed(4);

    const t1 = document.getElementById("dockTimer");
    const c1 = document.getElementById("dockCost");
    const t2 = document.getElementById("kpiRigDuration");
    const c2 = document.getElementById("kpiRigCost");
    if (t1) t1.textContent = hms;
    if (c1) c1.textContent = costStr;
    if (t2) t2.textContent = hms;
    if (c2) c2.textContent = costStr;
  }

  /* ---------- View 1: Game Library ---------- */
  function renderLibrary(data) {
    const items = (data.library && data.library.items) ? data.library.items : [];
    document.getElementById("navLibraryCount").textContent = String(items.length);

    const latestId = data.saves.latest_snapshot_id;
    const steamInfo = data.steam || {};
    const steamBtnLabel = document.getElementById("btnOpenSteamLabel");
    if (steamBtnLabel) {
      steamBtnLabel.textContent = steamInfo.connected
        ? ("Steam Yenile (" + (steamInfo.game_count || 0) + ")")
        : "Steam Bağla";
    }
    if (state.route === "library") {
      if (steamInfo.connected) {
        document.getElementById("screenSubline").textContent =
          "Steam: " + (steamInfo.persona_name || steamInfo.steam_id) +
          " · " + (steamInfo.game_count || 0) + " oyun" +
          (latestId ? (" · Son kayıt: " + latestId) : "");
      } else {
        document.getElementById("screenSubline").textContent = latestId
          ? ("Son kayıt otomatik yüklenecek (" + latestId + ") · Geçici NVMe disk ($0/ay sabit maliyet)")
          : "Geçici NVMe disk modu ($0/ay sabit maliyet) · İlk oturum kapanışında kayıtlarınız yerel kasaya alınır";
      }
    }

    // Live / Provisioning Banner inside Library
    const banner = document.getElementById("libraryLiveBanner");
    const active = data.active_session;
    const job = data.job;
    const lastLog = (job.logs && job.logs.length) ? job.logs[job.logs.length - 1] : "";
    const bannerSig = JSON.stringify([
      Boolean(active),
      active ? active.pod_id : "",
      active ? active.gpu_name : "",
      active ? active.active_game_title : "",
      active ? active.moonlight_endpoint : "",
      Boolean(job.running),
      job.stage,
      Boolean(job.last_error),
      job.active_game_title || "",
      job.running ? lastLog : ""
    ]);
    if (shouldRender("libBanner", bannerSig)) {
      if (active || job.running) {
        banner.style.display = "block";
        document.getElementById("libPipelineTrack").innerHTML = buildPipelineHtml(job.stage, Boolean(job.last_error));
        const stPill = document.getElementById("libBannerStatus");
        const bTitle = document.getElementById("libBannerTitle");
        const bMeta = document.getElementById("libBannerMeta");
        const bActions = document.getElementById("libBannerActions");

        if (job.running) {
          stPill.className = "pill warn";
          stPill.textContent = "İŞLEMDE";
          bTitle.textContent = (job.active_game_title ? job.active_game_title + " · " : "") + "Bulut sunucu hazırlanıyor";
          bMeta.textContent = lastLog;
          bActions.innerHTML = '<button type="button" class="btn btn-sm" data-action="dock-view-rig">Detaylar</button>';
        } else if (active) {
          stPill.className = "pill pos";
          stPill.textContent = "YAYINDA";
          bTitle.textContent = (active.active_game_title || "Steam") + " · " + active.gpu_name;
          bMeta.innerHTML = 'Adres: <code class="token-code">' + esc(active.moonlight_endpoint || "-") + "</code>";
          bActions.innerHTML =
            '<button type="button" class="btn btn-sm btn-primary" data-action="dock-moonlight">Moonlight Aç</button>' +
            '<button type="button" class="btn btn-sm" data-action="quick-checkpoint">Ara Kayıt Al</button>' +
            '<button type="button" class="btn btn-sm btn-danger" data-action="dock-stop">Kaydet ve Kapat</button>';
        }
      } else {
        banner.style.display = "none";
      }
    }

    const q = state.searchQuery.trim().toLowerCase();
    const filtered = items.filter(function (g) {
      if (state.libraryFilter === "pinned" && !g.pinned) return false;
      if (state.libraryFilter === "saved" && !g.has_verified_save) return false;
      if (q && g.title.toLowerCase().indexOf(q) < 0 && g.genre.toLowerCase().indexOf(q) < 0) return false;
      return true;
    });

    const gridSig = JSON.stringify([
      state.libraryFilter,
      q,
      Boolean(active),
      Boolean(job.running),
      filtered.map(function (g) {
        return [
          g.game_id, g.title, g.genre, g.cover_url || "", g.accent_seed || 1,
          g.moonlight_app || "Steam", g.steam_app_id || 0, g.estimated_install_gb,
          Boolean(g.size_checked), Boolean(g.fits_ephemeral_disk), Boolean(g.has_verified_save), Boolean(g.pinned)
        ];
      })
    ]);
    if (!shouldRender("libGrid", gridSig)) return;

    const grid = document.getElementById("gamesGrid");
    if (filtered.length === 0) {
      grid.innerHTML = '<div class="empty-box">Seçili filtreye uygun oyun bulunamadı. Üstteki "Oyun Ekle" düğmesiyle kütüphanenizi genişletebilirsiniz.</div>';
      return;
    }

    grid.innerHTML = filtered.map(function (g) {
      const fallbackUri = buildCoverDataUri(g);
      const coverSrc = g.cover_url ? esc(g.cover_url) : fallbackUri;
      const savePill = g.has_verified_save
        ? '<span class="pill pos">Yerel kayıt hazır</span>'
        : '<span class="pill">Steam Cloud</span>';
      const diskText = (g.estimated_install_gb != null && g.estimated_install_gb > 0)
        ? (g.fits_ephemeral_disk
          ? (g.estimated_install_gb + " GB · Disk uygun")
          : (g.estimated_install_gb + " GB · Ayarlardan diski büyütün"))
        : ((!g.size_checked && g.steam_app_id) ? "Disk boyutu alınıyor..." : "Boyut bilgisi yok");
      const playLabel = active ? "Hemen Bağlan" : "Oyna";

      return (
        '<article class="game-card">' +
          '<div class="game-cover-wrap">' +
            '<img class="game-cover-img" src="' + coverSrc + '" data-fallback="' + fallbackUri + '" alt="' + esc(g.title) + ' kapak görseli" loading="lazy" />' +
            '<div class="game-cover-badges">' +
              savePill +
              '<button type="button" class="pin-btn" data-pin-game="' + esc(g.game_id) + '" aria-pressed="' + (g.pinned ? "true" : "false") + '" aria-label="' + esc(g.title) + ' sabitle">' +
                '<svg viewBox="0 0 24 24" fill="' + (g.pinned ? "currentColor" : "none") + '" stroke="currentColor" stroke-width="1.7"><path d="M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01L12 2z"/></svg>' +
              "</button>" +
            "</div>" +
          "</div>" +
          '<div class="game-body">' +
            "<div>" +
              '<h2 class="game-title">' + esc(g.title) + "</h2>" +
              '<p class="game-meta">' + esc(g.genre) + "</p>" +
            "</div>" +
            '<div class="game-foot">' +
              '<span class="game-disk-note num">' + esc(diskText) + "</span>" +
              '<div style="display:flex; gap:6px; align-items:center;">' +
                '<button type="button" class="btn btn-ghost btn-sm" data-edit-game="' + esc(g.game_id) + '" aria-label="' + esc(g.title) + ' düzenle">Düzenle</button>' +
                (g.game_id !== "steam-big-picture"
                  ? '<button type="button" class="btn btn-ghost btn-sm" data-delete-game="' + esc(g.game_id) + '" aria-label="' + esc(g.title) + ' kaldır">Sil</button>'
                  : "") +
                '<button type="button" class="btn btn-primary btn-sm" data-play-game="' + esc(g.game_id) + '"' + (job.running ? " disabled" : "") + ">" +
                  '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5.5v13l10.5-6.5L8 5.5Z"/></svg>' +
                  "<span>" + playLabel + "</span>" +
                "</button>" +
              "</div>" +
            "</div>" +
          "</div>" +
        "</article>"
      );
    }).join("");

    grid.querySelectorAll("img.game-cover-img").forEach(function (img) {
      img.addEventListener("error", function () {
        const fb = img.getAttribute("data-fallback");
        if (fb && img.src !== fb) img.src = fb;
      }, { once: true });
    });
  }

  /* ---------- View 2: Rig & Stream Control ---------- */
  function renderRigView(data) {
    const active = data.active_session;
    const job = data.job;
    const prefs = data.preferences;

    // Populate preferred GPUs dropdown once
    const gpuSel = document.getElementById("rigGpuSelect");
    if (gpuSel.options.length <= 1 && prefs.gpu_preferences) {
      prefs.gpu_preferences.forEach(function (g) {
        const opt = document.createElement("option");
        opt.value = g;
        opt.textContent = g;
        gpuSel.appendChild(opt);
      });
    }

    document.getElementById("rigBudgetPill").textContent = "Tavan $" + Number(prefs.max_hourly_price_usd).toFixed(2) + "/saat";
    document.getElementById("kpiRigIdle").textContent = "Boşta kapanma: " + prefs.idle_timeout_minutes + " dk";
    document.getElementById("kpiRigCheckpoint").textContent = "Oto-kayıt: her " + prefs.checkpoint_interval_minutes + " dk";

    if (shouldRender("rigPipeline", job.stage + "|" + (job.last_error ? "1" : "0"))) {
      document.getElementById("rigPipelineTrack").innerHTML = buildPipelineHtml(job.stage, Boolean(job.last_error));
    }

    const idleForm = document.getElementById("rigIdleForm");
    const activeControls = document.getElementById("rigActiveControls");

    if (active) {
      idleForm.style.display = "none";
      activeControls.style.display = "block";
      document.getElementById("kpiRigState").textContent = job.running ? "Senkronize" : "Yayında";
      document.getElementById("kpiRigGpu").textContent = active.gpu_name + " · " + active.datacenter_id;
      document.getElementById("kpiRigRate").textContent = "$" + Number(active.hourly_price_usd).toFixed(3) + " / saat";
      const saveSig = active.last_snapshot_id || "__new__";
      if (shouldRender("rigSave", saveSig)) {
        document.getElementById("kpiRigSave").innerHTML = active.last_snapshot_id
          ? ('<code class="token-code">' + esc(active.last_snapshot_id.slice(0, 15)) + "</code>")
          : "Yeni profil";
      }
      document.getElementById("activeEndpointCode").textContent = active.moonlight_endpoint || "Atanıyor...";
      document.getElementById("rigStageCaption").textContent = "Pod " + active.pod_id + " aktif ve Moonlight akışına hazır";

      const webLink = document.getElementById("linkSunshineWeb");
      if (active.sunshine_web_url) {
        webLink.href = active.sunshine_web_url;
        webLink.style.display = "inline-flex";
      } else {
        webLink.style.display = "none";
      }

      const credsRow = document.getElementById("sunshineCredsRow");
      if (credsRow) {
        if (active.sunshine_password) {
          credsRow.style.display = "grid";
          document.getElementById("activeSunshineUser").textContent = active.sunshine_user || "gamer";
          document.getElementById("activeSunshinePass").textContent = active.sunshine_password;
        } else {
          credsRow.style.display = "none";
        }
      }

      document.getElementById("btnTakeCheckpoint").disabled = job.running;
      document.getElementById("btnShutdownRig").disabled = job.running;
      updateLiveTickers();
    } else {
      idleForm.style.display = "block";
      activeControls.style.display = "none";
      document.getElementById("kpiRigState").textContent = job.running ? "Kuruluyor" : "Hazır";
      document.getElementById("kpiRigGpu").textContent = job.running ? (job.name || "İşlemde") : "Aktif kiralama yok";
      document.getElementById("kpiRigDuration").textContent = "00:00:00";
      document.getElementById("kpiRigCost").textContent = "$0.0000";
      document.getElementById("kpiRigRate").textContent = "$0.000 / saat";
      const latestId = data.saves.latest_snapshot_id;
      if (shouldRender("rigSave", latestId || "__clean__")) {
        document.getElementById("kpiRigSave").innerHTML = latestId
          ? ('<code class="token-code">' + esc(latestId.slice(0, 15)) + "</code>")
          : "Temiz profil";
      }
      document.getElementById("rigStageCaption").textContent = job.running
        ? "Sunucu kiralanıyor ve yerel kayıtlarınız karşıya aktarılıyor..."
        : "Beklemede · Başlatıldığında 5 aşama otomatik yürütülür";
      document.getElementById("btnStartRigMain").disabled = job.running;
    }

    // Terminal output (only update & auto-scroll when logs change)
    const term = document.getElementById("terminalOutput");
    const meta = document.getElementById("consoleStatusMeta");
    meta.textContent = job.running ? ("Çalışıyor: " + job.name) : "Hazır";
    if (job.logs && job.logs.length > 0) {
      const joinedLogs = job.logs.join("\n");
      if (shouldRender("logs", joinedLogs)) {
        const pre = term.parentElement;
        const nearBottom = (pre.scrollHeight - pre.scrollTop - pre.clientHeight) < 48;
        term.textContent = joinedLogs;
        if (nearBottom) {
          pre.scrollTop = pre.scrollHeight;
        }
      }
    }
  }

  /* ---------- View 3: GPU Market ---------- */
  async function loadGpus() {
    const tbody = document.getElementById("gpuTableRows");
    tbody.innerHTML = '<tr><td colspan="7" class="panel-meta" style="padding:22px;">RunPod GPU kataloğu yükleniyor...</td></tr>';
    try {
      const data = await api("/api/gpus");
      state.gpus = data.items || [];
      state.gpusLoaded = true;
      renderGpuTable();
    } catch (err) {
      tbody.innerHTML = '<tr><td colspan="7" style="padding:22px; color:var(--pill-negative-ink);">GPU listesi alınamadı: ' + esc(err.message) + "</td></tr>";
    }
  }

  function renderGpuTable() {
    if (!state.gpusLoaded) return;
    const tbody = document.getElementById("gpuTableRows");
    const q = state.searchQuery.trim().toLowerCase();

    let rows = state.gpus.filter(function (g) {
      if (state.gpuTab === "budget" && !g.within_budget) return false;
      if (state.gpuTab === "preferred" && !g.preferred) return false;
      if (q && g.display_name.toLowerCase().indexOf(q) < 0) return false;
      return true;
    });

    rows = rows.slice().sort(function (a, b) {
      if (state.gpuSort === "vram") {
        return (b.vram_gb - a.vram_gb) || ((a.price_usd || 99) - (b.price_usd || 99));
      }
      return ((a.price_usd || 99) - (b.price_usd || 99));
    });

    document.getElementById("gpuCountLabel").textContent = rows.length + " GPU listeleniyor";

    const busy = Boolean(state.overview && (state.overview.job.running || state.overview.active_session));
    const gpuSig = JSON.stringify([
      state.gpuTab,
      state.gpuSort,
      q,
      busy,
      rows.map(function (g) {
        return [g.gpu_id, g.display_name, g.vram_gb, g.community_price_usd, g.secure_price_usd, g.price_usd, g.available, g.stock_status || "", g.preferred];
      })
    ]);
    if (!shouldRender("gpuTable", gpuSig)) return;

    if (rows.length === 0) {
      tbody.innerHTML = '<tr><td colspan="7" class="panel-meta" style="padding:22px;">Seçili filtreye uyan GPU bulunamadı. "Tüm Katalog" sekmesine geçebilirsiniz.</td></tr>';
      return;
    }

    tbody.innerHTML = rows.map(function (g) {
      const comm = g.community_price_usd != null ? ("$" + g.community_price_usd.toFixed(3)) : "-";
      const sec = g.secure_price_usd != null ? ("$" + g.secure_price_usd.toFixed(3)) : "-";
      const monthly = g.price_usd != null ? ("$" + (g.price_usd * 30).toFixed(2)) : "-";
      const stLow = String(g.stock_status || "").toLowerCase();
      let stockPill;
      if (stLow === "high") {
        stockPill = '<span class="pill pos">Yüksek stok</span>';
      } else if (stLow === "medium") {
        stockPill = '<span class="pill pos">Orta stok</span>';
      } else if (stLow === "low") {
        stockPill = '<span class="pill warn">Az stok</span>';
      } else if (g.available) {
        stockPill = '<span class="pill pos">Müsait</span>';
      } else {
        stockPill = '<span class="pill neg">Stok yok</span>';
      }

      return (
        "<tr>" +
          "<td><strong>" + esc(g.display_name) + "</strong>" + (g.preferred ? ' <span class="pill" style="margin-left:6px;">Tercih</span>' : "") + "</td>" +
          '<td class="n num">' + g.vram_gb + " GB</td>" +
          '<td class="n num">' + comm + "</td>" +
          '<td class="n num">' + sec + "</td>" +
          '<td class="n num">' + monthly + "</td>" +
          "<td>" + stockPill + "</td>" +
          '<td class="n">' +
            '<button type="button" class="btn btn-sm btn-primary" data-launch-gpu="' + esc(g.display_name) + '"' + ((!g.available || busy) ? " disabled" : "") + ">Başlat</button>" +
          "</td>" +
        "</tr>"
      );
    }).join("");
  }

  /* ---------- View 4: Pure SVG Analytics Charts + Save Vault ---------- */
  function niceCeiling(maxVal) {
    if (maxVal <= 0) return 1.0;
    const step = maxVal <= 0.5 ? 0.1 : (maxVal <= 2 ? 0.5 : (maxVal <= 10 ? 2 : 5));
    return Math.ceil((maxVal * 1.12) / step) * step;
  }

  function renderSpendCharts(historyItems) {
    const chron = (historyItems || [])
      .slice(0, 10)
      .sort(function (a, b) { return Date.parse(a.started_at) - Date.parse(b.started_at); });
    const values = chron.map(function (h) { return Number((h.estimated_cost_usd || 0).toFixed(4)); });
    const cumulative = [];
    let runSum = 0;
    values.forEach(function (v) {
      runSum = Number((runSum + v).toFixed(4));
      cumulative.push(runSum);
    });

    const labels = chron.map(function (h) {
      const d = new Date(h.started_at);
      return isNaN(d.getTime()) ? "-" : (twoDigit(d.getMonth() + 1) + "/" + twoDigit(d.getDate()));
    });

    document.getElementById("chartPerSession").innerHTML = drawCartesianSvg(values, labels, "bars");
    document.getElementById("chartCumulative").innerHTML = drawCartesianSvg(cumulative, labels, "line");
  }

  function drawCartesianSvg(series, labels, kind) {
    const W = 520;
    const H = 196;
    const padL = 52;
    const padR = 16;
    const padT = 14;
    const padB = 30;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const maxVal = series.length ? Math.max.apply(null, series) : 0;
    const topTick = niceCeiling(maxVal);
    const ticks = [0, topTick * 0.25, topTick * 0.5, topTick * 0.75, topTick];

    let gridSvg = "";
    ticks.forEach(function (t, idx) {
      const y = padT + plotH - (t / topTick) * plotH;
      const stroke = idx === 0 ? "#3d3d3d" : "#2b2b2b";
      gridSvg += '<line x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (W - padR) + '" y2="' + y.toFixed(1) + '" stroke="' + stroke + '" stroke-width="1"/>';
      gridSvg += '<text x="' + (padL - 8) + '" y="' + (y + 4).toFixed(1) + '" text-anchor="end" fill="#949494" font-size="11">$' + t.toFixed(2) + "</text>";
    });

    let marksSvg = "";
    let xAxisSvg = "";

    if (series.length === 0) {
      const baseY = padT + plotH;
      marksSvg = '<line x1="' + padL + '" y1="' + baseY + '" x2="' + (W - padR) + '" y2="' + baseY + '" stroke="#c6f24e" stroke-width="2"/>';
      xAxisSvg = '<text x="' + (padL + plotW / 2) + '" y="' + (H - 8) + '" text-anchor="middle" fill="#949494" font-size="11">Henüz tamamlanan oturum yok ($0.00)</text>';
    } else if (kind === "bars") {
      const slotW = plotW / series.length;
      const barW = Math.min(34, Math.max(10, slotW * 0.56));
      series.forEach(function (val, i) {
        const cx = padL + slotW * i + slotW / 2;
        const barH = val > 0 ? Math.max(2, (val / topTick) * plotH) : 0;
        const y = padT + plotH - barH;
        if (barH > 0) {
          marksSvg += '<rect x="' + (cx - barW / 2).toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + barH.toFixed(1) + '" fill="#c6f24e"/>';
        }
        if (series.length <= 6 || i % 2 === 0 || i === series.length - 1) {
          xAxisSvg += '<text x="' + cx.toFixed(1) + '" y="' + (H - 8) + '" text-anchor="middle" fill="#949494" font-size="11">' + esc(labels[i]) + "</text>";
        }
      });
    } else {
      const pts = series.map(function (val, i) {
        const x = series.length === 1 ? (padL + plotW / 2) : (padL + (i / (series.length - 1)) * plotW);
        const y = padT + plotH - (val / topTick) * plotH;
        return x.toFixed(1) + "," + y.toFixed(1);
      });
      if (pts.length === 1) {
        const xy = pts[0].split(",");
        marksSvg = '<circle cx="' + xy[0] + '" cy="' + xy[1] + '" r="3.5" fill="#c6f24e"/>';
      } else {
        marksSvg = '<polyline fill="none" stroke="#c6f24e" stroke-width="2" points="' + pts.join(" ") + '"/>';
      }
      series.forEach(function (_v, i) {
        const x = series.length === 1 ? (padL + plotW / 2) : (padL + (i / (series.length - 1)) * plotW);
        if (series.length <= 6 || i % 2 === 0 || i === series.length - 1) {
          xAxisSvg += '<text x="' + x.toFixed(1) + '" y="' + (H - 8) + '" text-anchor="middle" fill="#949494" font-size="11">' + esc(labels[i]) + "</text>";
        }
      });
    }

    return '<svg class="chart-svg" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="Harcama grafiği">' + gridSvg + marksSvg + xAxisSvg + "</svg>";
  }

  function renderSavesView(data) {
    const saves = data.saves.items || [];
    const latestId = data.saves.latest_snapshot_id;
    const hist = data.history.items || [];

    document.getElementById("navSavesCount").textContent = String(saves.length);
    document.getElementById("vaultDirCode").textContent = data.environment.vault_dir;
    document.getElementById("kpiVaultCount").textContent = String(saves.length);
    document.getElementById("kpiVaultLatest").textContent = latestId ? ("Aktif: " + latestId) : "Henüz kayıt alınmadı";
    document.getElementById("kpiTotalMinutes").textContent = data.history.total_playtime_minutes.toFixed(0) + " dk";
    document.getElementById("kpiTotalSessions").textContent = data.history.session_count + " tamamlanan oturum";

    // Recompute displayed total strictly from history items so numbers reconcile
    const sumDisplayed = hist.reduce(function (acc, h) { return acc + Number(h.estimated_cost_usd || 0); }, 0);
    const totalSpend = data.history.session_count <= hist.length ? sumDisplayed : data.history.total_estimated_spend_usd;
    document.getElementById("kpiTotalSpend").textContent = "$" + Number(totalSpend).toFixed(4);

    const chartSig = JSON.stringify(hist.slice(0, 10).map(function (h) {
      return [h.started_at, h.estimated_cost_usd];
    }));
    if (shouldRender("charts", chartSig)) {
      renderSpendCharts(hist);
    }

    const q = state.searchQuery.trim().toLowerCase();
    const filteredSaves = saves.filter(function (s) {
      if (!q) return true;
      const gamesStr = (s.ludusavi_games || []).join(" ").toLowerCase();
      return s.snapshot_id.toLowerCase().indexOf(q) >= 0 || gamesStr.indexOf(q) >= 0 || (s.note || "").toLowerCase().indexOf(q) >= 0;
    });

    const savesSig = JSON.stringify([latestId || "", q, filteredSaves.map(function (s) {
      return [s.snapshot_id, s.created_at, s.file_count, s.size_bytes, s.steam_cloud_synced, s.note || "", s.ludusavi_games || []];
    })]);
    if (shouldRender("savesTable", savesSig)) {
      const sBody = document.getElementById("savesTableRows");
      if (filteredSaves.length === 0) {
        sBody.innerHTML = '<tr><td colspan="8" class="panel-meta" style="padding:20px;">Kayıt paketi bulunmuyor. İlk oyun oturumunuz kapandığında kayıtlar burada listelenir.</td></tr>';
      } else {
        sBody.innerHTML = filteredSaves.map(function (s) {
          const isLatest = s.snapshot_id === latestId;
          const games = (s.ludusavi_games && s.ludusavi_games.length) ? s.ludusavi_games.join(", ") : "Steam oturum ve genel profil";
          const kb = (s.size_bytes / 1024).toFixed(1) + " KB";
          const integrity = s.steam_cloud_synced
            ? '<span class="pill pos">Steam + SHA-256</span>'
            : '<span class="pill">Yerel SHA-256</span>';

          return (
            "<tr>" +
              '<td><code class="token-code">' + esc(s.snapshot_id) + "</code>" + (isLatest ? ' <span class="pill pos" style="margin-left:6px;">Aktif</span>' : "") + "</td>" +
              '<td class="num">' + esc(new Date(s.created_at).toLocaleString()) + "</td>" +
              "<td>" + esc(games) + "</td>" +
              '<td class="n num">' + s.file_count + "</td>" +
              '<td class="n num">' + kb + "</td>" +
              "<td>" + integrity + "</td>" +
              "<td>" + esc(s.note || "-") + "</td>" +
              '<td class="n">' +
                (isLatest
                  ? '<span class="panel-meta">Seçili</span>'
                  : '<button type="button" class="btn btn-sm" data-rollback-id="' + esc(s.snapshot_id) + '">Bu Kayda Dön</button>') +
              "</td>" +
            "</tr>"
          );
        }).join("");
      }
    }

    const histSig = JSON.stringify(hist.map(function (h) {
      return [h.session_id, h.duration_minutes, h.estimated_cost_usd, h.end_reason || ""];
    }));
    if (shouldRender("historyTable", histSig)) {
      const hBody = document.getElementById("historyTableRows");
      if (hist.length === 0) {
        hBody.innerHTML = '<tr><td colspan="4" class="panel-meta" style="padding:18px;">Tamamlanmış oturum kaydı yok.</td></tr>';
      } else {
        hBody.innerHTML = hist.map(function (h) {
          return (
            "<tr>" +
              "<td><strong>" + esc(h.gpu_name || h.pod_id) + '</strong><span class="cell-sub">' + esc(h.datacenter_id || "EU") + "</span></td>" +
              '<td class="n num">' + Number(h.duration_minutes).toFixed(1) + " dk</td>" +
              '<td class="n num">$' + Number(h.estimated_cost_usd || 0).toFixed(4) + "</td>" +
              '<td><span class="pill">' + esc(h.end_reason || "normal") + "</span></td>" +
            "</tr>"
          );
        }).join("");
      }
    }
  }

  /* ---------- Global Error Banner ---------- */
  function renderErrorBanner(job) {
    const errText = (job && job.last_error) ? String(job.last_error) : "";
    if (!shouldRender("errorBanner", errText)) return;
    const box = document.getElementById("globalErrorBox");
    if (errText) {
      box.style.display = "flex";
      const needsForce = errText.indexOf("NOT terminated to protect saves") >= 0;
      box.innerHTML =
        '<div style="flex:1; min-width:0;"><strong>İşlem uyarısı:</strong> ' + esc(errText) + "</div>" +
        '<div style="display:flex; gap:8px; align-items:center; flex:none;">' +
          (needsForce
            ? '<button type="button" class="btn btn-sm btn-danger" id="btnForceTerminateErr">Yedeksiz Zorla Kapat</button>'
            : "") +
          '<button type="button" class="btn btn-ghost btn-sm" id="btnDismissErr" aria-label="Uyarıyı kapat">Kapat</button>' +
        "</div>";
      const forceBtn = document.getElementById("btnForceTerminateErr");
      if (forceBtn) {
        forceBtn.addEventListener("click", function () { requestShutdown(true); });
      }
      const dismissBtn = document.getElementById("btnDismissErr");
      if (dismissBtn) {
        dismissBtn.addEventListener("click", function () {
          renderCache.errorBanner = "";
          box.style.display = "none";
          if (state.overview && state.overview.job) {
            state.overview.job.last_error = null;
          }
          api("/api/system/clear-error", "POST", {}).catch(function () {});
        });
      }
    } else {
      box.style.display = "none";
    }
  }

  function syncStreamPresetFromPrefs(prefs) {
    if (state.presetTouched || !prefs) return;
    const sel = document.getElementById("globalStreamPreset");
    if (!sel) return;
    const key = String(prefs.width || 1920) + "x" + String(prefs.height || 1080) + "@" + String(prefs.fps || 60);
    if (sel.value === key) return;
    for (let i = 0; i < sel.options.length; i++) {
      if (sel.options[i].value === key) {
        sel.value = key;
        return;
      }
    }
  }

  function renderAll() {
    if (!state.overview) return;
    const data = state.overview;
    syncStreamPresetFromPrefs(data.preferences);
    document.getElementById("platformScope").textContent = data.environment.os + " · Yerleşik Uygulama";
    renderBootstrapAndOnboarding(data);
    renderReadiness(data.environment, data.bootstrap, data.account);
    renderAccountMetrics(data.account);
    renderDock(data);
    renderErrorBanner(data.job);
    renderLibrary(data);
    renderRigView(data);
    renderSavesView(data);
    if (state.gpusLoaded) renderGpuTable();
  }

  function nextPollDelayMs() {
    if (!state.overview) return 3000;
    const active = Boolean(state.overview.active_session);
    const jobBusy = Boolean(state.overview.job && state.overview.job.running);
    const bootBusy = Boolean(state.overview.bootstrap && state.overview.bootstrap.running);
    return (active || jobBusy || bootBusy) ? 2500 : 8000;
  }

  function scheduleNextPoll() {
    if (pollTimerId) {
      clearTimeout(pollTimerId);
      pollTimerId = null;
    }
    pollTimerId = setTimeout(function () {
      if (document.hidden) {
        scheduleNextPoll();
        return;
      }
      refreshOverview(false);
    }, nextPollDelayMs());
  }

  async function refreshOverview(reconcile) {
    if (overviewInFlight) return;
    overviewInFlight = true;
    try {
      const data = await api("/api/overview" + (reconcile ? "?refresh=1" : ""));
      state.overview = data;
      renderAll();
    } catch (err) {
      console.error("Overview refresh error:", err);
    } finally {
      overviewInFlight = false;
      scheduleNextPoll();
    }
  }

  /* ---------- User Actions ---------- */
  async function playGameById(gameId) {
    const items = (state.overview && state.overview.library && state.overview.library.items) || [];
    const game = items.find(function (g) { return g.game_id === gameId; });
    if (game && game.compat_warning) {
      const accepted = await askConfirm({
        title: game.title + " çalışmayabilir",
        message: game.compat_warning,
        confirmLabel: "Yine de başlat"
      });
      if (!accepted) return;
    }
    const preset = currentStreamPreset();
    try {
      const res = await api("/api/library/play", "POST", {
        game_id: gameId,
        width: preset.width,
        height: preset.height,
        fps: preset.fps,
        auto_launch_moonlight: true
      });
      if (res.mode === "direct_stream") {
        showToast(res.message);
      } else {
        showToast(res.game_title + " için bulut sunucu hazırlanıyor...");
      }
      refreshOverview(false);
    } catch (err) {
      showToast("Başlatma hatası: " + err.message);
    }
  }

  async function startRigFromPanel(gpuOverride) {
    const preset = currentStreamPreset();
    const gpuVal = gpuOverride != null ? gpuOverride : (document.getElementById("rigGpuSelect").value || null);
    const dcVal = document.getElementById("rigDcSelect").value || null;
    const autoMl = document.getElementById("rigAutoMoonlight").checked;

    try {
      await api("/api/session/up", "POST", {
        gpu: gpuVal,
        datacenter: dcVal,
        width: preset.width,
        height: preset.height,
        fps: preset.fps,
        auto_launch_moonlight: autoMl,
        default_app: state.launchAppTarget,
        game_title: state.launchAppTarget === "Desktop" ? "Uzak Masaüstü" : "Steam Big Picture"
      });
      showToast("Bulut GPU sunucusu başlatılıyor...");
      setRoute("rig");
      refreshOverview(false);
    } catch (err) {
      showToast("Hata: " + err.message);
    }
  }

  async function requestCheckpoint(noteText) {
    try {
      await api("/api/session/sync", "POST", { note: noteText || "panel-checkpoint" });
      showToast("Ara kayıt (checkpoint) başlatıldı...");
      refreshOverview(false);
    } catch (err) {
      showToast("Yedekleme hatası: " + err.message);
    }
  }

  async function requestShutdown(forceTerminate) {
    const promptText = forceTerminate
      ? "Son kayıt alınmadan sunucu zorla kapatılacak. Kaydedilmemiş ilerlemeniz silinebilir."
      : "Steam kapatılacak, kayıtlarınız bilgisayarınıza indirilip SHA-256 ile doğrulandıktan sonra sunucu silinecek.";
    const ok = await askConfirm({
      title: forceTerminate ? "Zorla Sonlandırma Onayı" : "Kaydet ve Sunucuyu Kapat",
      message: promptText,
      confirmLabel: forceTerminate ? "Zorla Kapat" : "Kaydet ve Kapat",
      danger: true
    });
    if (!ok) return;
    try {
      await api("/api/session/down", "POST", {
        force_terminate: Boolean(forceTerminate),
        skip_backup: false
      });
      showToast("Güvenli yedekleme ve kapatma işlemi başlatıldı...");
      refreshOverview(false);
    } catch (err) {
      showToast("Hata: " + err.message);
    }
  }

  async function openMoonlightClient(pairOnly) {
    const preset = currentStreamPreset();
    const pairBtn = document.getElementById("btnPairMoonlight");
    const connBtn = document.getElementById("btnConnectMoonlight");
    if (pairBtn) pairBtn.disabled = true;
    if (connBtn) connBtn.disabled = true;
    showToast(pairOnly ? "Moonlight otomatik eşleştiriliyor..." : "Moonlight bağlantısı hazırlanıyor...");
    try {
      const res = await api("/api/session/moonlight", "POST", {
        pair_only: Boolean(pairOnly),
        width: preset.width,
        height: preset.height,
        fps: preset.fps
      });
      showToast(res.message);
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
      refreshOverview(false);
    } finally {
      if (pairBtn) pairBtn.disabled = false;
      if (connBtn) connBtn.disabled = false;
    }
  }

  async function verifyRunPodApi(overrideKey) {
    const out = document.getElementById("apiVerifyResult");
    const btn = document.getElementById("btnVerifyApi");
    if (btn) btn.disabled = true;
    if (out) {
      out.style.color = "var(--muted)";
      out.textContent = "RunPod hesabı doğrulanıyor...";
    }
    try {
      const body = overrideKey ? { api_key: overrideKey } : {};
      const res = await api("/api/system/verify", "POST", body);
      const bal = res.balance_usd != null ? ("$" + Number(res.balance_usd).toFixed(2)) : "N/A";
      const summary = "Bağlantı başarılı · Bakiye: " + bal + " · " + res.available_gpus + "/" + res.total_gpus + " GPU müsait";
      if (out) {
        out.style.color = "var(--positive)";
        out.textContent = summary;
      }
      showToast(summary);
      refreshOverview(false);
    } catch (err) {
      if (out) {
        out.style.color = "var(--pill-negative-ink)";
        out.textContent = "Doğrulama hatası: " + err.message;
      }
      showToast("API doğrulama hatası: " + err.message);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  /* ---------- Settings Form ---------- */
  function updateSettingsPreviews() {
    const maxPrice = Number(document.getElementById("cfgMaxPrice").value) || 0;
    const bitrate = Number(document.getElementById("cfgBitrate").value) || 0;
    document.getElementById("cfgMonthlyEstimate").textContent = "$" + (maxPrice * 30).toFixed(2) + " / ay";
    document.getElementById("cfgMbpsPreview").textContent = (bitrate / 1000).toFixed(1) + " Mbps";
  }

  async function loadSettingsForm() {
    try {
      const cfg = await api("/api/config");
      document.getElementById("cfgFileMeta").textContent = cfg._meta.config_path;
      document.getElementById("cfgApiKeyMeta").textContent = cfg._meta.has_api_key
        ? ("Kayıtlı (" + cfg._meta.api_key_preview + ")")
        : "Tanımlanmadı";
      document.getElementById("cfgApiKey").value = "";
      document.getElementById("cfgTailscaleKey").value = "";
      document.getElementById("cfgDockerImage").value = cfg.provider.docker_image || "";
      document.getElementById("cfgCloudType").value = cfg.provider.cloud_type || "COMMUNITY";
      document.getElementById("cfgDatacenters").value = (cfg.provider.allowed_datacenters || []).join(", ");
      document.getElementById("cfgMaxPrice").value = cfg.provider.max_hourly_price_usd;
      document.getElementById("cfgMinVram").value = cfg.provider.min_vram_gb;
      document.getElementById("cfgEphemeralGb").value = cfg.storage.ephemeral_volume_gb;
      document.getElementById("cfgWidth").value = cfg.moonlight.width;
      document.getElementById("cfgHeight").value = cfg.moonlight.height;
      document.getElementById("cfgFps").value = cfg.moonlight.fps;
      document.getElementById("cfgBitrate").value = cfg.moonlight.bitrate_kbps;
      const modeEl = document.getElementById("cfgDisplayMode");
      if (modeEl) modeEl.value = cfg.moonlight.display_mode || "fullscreen";
      const codecEl = document.getElementById("cfgVideoCodec");
      if (codecEl) codecEl.value = cfg.moonlight.video_codec || "HEVC";
      document.getElementById("cfgIdleMin").value = cfg.safety.idle_timeout_minutes;
      document.getElementById("cfgMaxSessionMin").value = cfg.safety.max_session_minutes;
      document.getElementById("cfgCheckpointMin").value = cfg.safety.checkpoint_interval_minutes;
      document.getElementById("cfgExtraPaths").value = (cfg.saves.extra_remote_paths || []).join(", ");
      document.getElementById("cfgSyncSteam").checked = Boolean(cfg.saves.sync_steam_config);
      document.getElementById("cfgSelfTerminate").checked = Boolean(cfg.safety.enable_remote_self_terminate);
      updateSettingsPreviews();
    } catch (err) {
      showToast("Ayarlar yüklenemedi: " + err.message);
    }
  }

  async function saveSettingsForm(ev) {
    if (ev) ev.preventDefault();
    const dcs = document.getElementById("cfgDatacenters").value.split(",").map(function (s) { return s.trim(); }).filter(Boolean);
    const extras = document.getElementById("cfgExtraPaths").value.split(",").map(function (s) { return s.trim(); }).filter(Boolean);

    const payload = {
      provider: {
        api_key: document.getElementById("cfgApiKey").value.trim(),
        tailscale_auth_key: document.getElementById("cfgTailscaleKey").value.trim(),
        docker_image: document.getElementById("cfgDockerImage").value.trim(),
        cloud_type: document.getElementById("cfgCloudType").value,
        allowed_datacenters: dcs,
        max_hourly_price_usd: Number(document.getElementById("cfgMaxPrice").value),
        min_vram_gb: Number(document.getElementById("cfgMinVram").value)
      },
      storage: {
        ephemeral_volume_gb: Number(document.getElementById("cfgEphemeralGb").value)
      },
      moonlight: {
        width: Number(document.getElementById("cfgWidth").value),
        height: Number(document.getElementById("cfgHeight").value),
        fps: Number(document.getElementById("cfgFps").value),
        bitrate_kbps: Number(document.getElementById("cfgBitrate").value),
        display_mode: (document.getElementById("cfgDisplayMode") || {}).value || "fullscreen",
        video_codec: (document.getElementById("cfgVideoCodec") || {}).value || "HEVC"
      },
      safety: {
        idle_timeout_minutes: Number(document.getElementById("cfgIdleMin").value),
        max_session_minutes: Number(document.getElementById("cfgMaxSessionMin").value),
        checkpoint_interval_minutes: Number(document.getElementById("cfgCheckpointMin").value),
        enable_remote_self_terminate: document.getElementById("cfgSelfTerminate").checked
      },
      saves: {
        sync_steam_config: document.getElementById("cfgSyncSteam").checked,
        extra_remote_paths: extras
      }
    };

    try {
      await api("/api/config", "POST", payload);
      showToast("Ayarlar kaydedildi.");
      await loadSettingsForm();
      refreshOverview(false);
    } catch (err) {
      showToast("Kayıt hatası: " + err.message);
    }
  }

  /* ---------- Orphan Pod Scanner ---------- */
  async function scanOrphans() {
    const pill = document.getElementById("orphanStatusPill");
    const box = document.getElementById("orphanBoxContent");
    pill.className = "pill warn";
    pill.textContent = "Taranıyor";
    box.textContent = "RunPod hesabı kontrol ediliyor...";
    try {
      const res = await api("/api/orphans");
      const pods = res.items || [];
      if (pods.length === 0) {
        pill.className = "pill pos";
        pill.textContent = "Temiz ($0/saat)";
        box.textContent = "Açık unutulmuş hiçbir runpod-now sunucusu bulunmadı.";
        return;
      }
      pill.className = "pill warn";
      pill.textContent = pods.length + " açık pod";
      box.innerHTML =
        '<div style="margin-bottom:10px; color:var(--text);">Hesabınızda çalışan podlar bulundu:</div>' +
        pods.map(function (p) {
          return '<div style="margin-bottom:6px;"><code class="token-code">' + esc(p.pod_id) + "</code> · " + esc(p.gpu_name || p.name) + " ($" + Number(p.hourly_price_usd || 0).toFixed(3) + "/saat)</div>";
        }).join("") +
        '<button type="button" class="btn btn-sm btn-danger" id="btnKillOrphansNow" style="margin-top:8px;">Tümünü Sonlandır</button>';
      document.getElementById("btnKillOrphansNow").addEventListener("click", async function () {
        const ok = await askConfirm({
          title: "Açık Podları Sonlandır",
          message: "Hesabınızda bulunan tüm açık runpod-now sunucuları hemen kapatılacak.",
          confirmLabel: "Tümünü Sonlandır",
          danger: true
        });
        if (!ok) return;
        const term = await api("/api/orphans/terminate", "POST", {});
        showToast(term.terminated.length + " pod kapatıldı.");
        scanOrphans();
        refreshOverview(true);
      });
    } catch (err) {
      pill.className = "pill neg";
      pill.textContent = "Hata";
      box.textContent = "Denetim yapılamadı: " + err.message;
    }
  }

  /* ---------- Event Wiring ---------- */
  function bindEvents() {
    // Sidebar navigation
    document.querySelectorAll(".nav-link").forEach(function (btn) {
      btn.addEventListener("click", function () {
        setRoute(btn.dataset.route, true);
      });
    });

    window.addEventListener("hashchange", function () {
      const h = window.location.hash.replace(/^#/, "");
      if (h) setRoute(h, false);
    });

    // Mobile drawer
    document.getElementById("btnOpenMenu").addEventListener("click", function () {
      document.getElementById("appSidebar").classList.add("open");
    });
    document.getElementById("btnCloseMenu").addEventListener("click", function () {
      document.getElementById("appSidebar").classList.remove("open");
    });

    const presetSel = document.getElementById("globalStreamPreset");
    if (presetSel) {
      presetSel.addEventListener("change", function () {
        state.presetTouched = true;
      });
    }

    const retryBootBtn = document.getElementById("btnRetryBootstrap");
    if (retryBootBtn) {
      retryBootBtn.addEventListener("click", async function () {
        try {
          await api("/api/system/bootstrap", "POST", { force: true });
          showToast("Moonlight otomatik kurulumu yeniden başlatıldı...");
          refreshOverview(false);
        } catch (err) {
          showToast("Kurulum başlatılamadı: " + err.message);
        }
      });
    }

    // Global Search + '/' shortcut
    const searchInput = document.getElementById("globalSearch");
    searchInput.addEventListener("input", function () {
      state.searchQuery = searchInput.value;
      renderAll();
    });
    document.addEventListener("keydown", function (ev) {
      const tag = (ev.target && ev.target.tagName) ? ev.target.tagName.toLowerCase() : "";
      const inField = tag === "input" || tag === "textarea" || tag === "select";
      if ((ev.key === "/" && !inField) || ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k")) {
        ev.preventDefault();
        searchInput.focus();
      }
    });

    // Readiness chips jump directly to settings field
    document.getElementById("readinessStrip").addEventListener("click", function (ev) {
      const chip = ev.target.closest("[data-focus-setting]");
      if (!chip) return;
      const fieldId = chip.getAttribute("data-focus-setting");
      setRoute("settings", true);
      setTimeout(function () {
        const el = document.getElementById(fieldId);
        if (el) el.focus();
      }, 80);
    });

    // Dock & Banner delegated actions
    document.body.addEventListener("click", async function (ev) {
      const actBtn = ev.target.closest("[data-action]");
      if (actBtn) {
        const act = actBtn.getAttribute("data-action");
        if (act === "dock-start") setRoute("rig", true);
        if (act === "dock-view-rig") setRoute("rig", true);
        if (act === "dock-moonlight") openMoonlightClient(false);
        if (act === "dock-stop") requestShutdown(false);
        if (act === "quick-checkpoint") requestCheckpoint("kutuphane-checkpoint");
        if (act === "refresh-balance") {
          api("/api/account/refresh", "POST", {}).then(function (acc) {
            if (state.overview) {
              state.overview.account = acc;
              renderReadiness(state.overview.environment, state.overview.bootstrap, acc);
              renderAccountMetrics(acc);
            }
            showToast("RunPod bakiyesi güncellendi: " + formatBalance(acc.balance_usd));
          }).catch(function (err) {
            showToast("Bakiye alınamadı: " + err.message);
          });
        }
        return;
      }

      const playBtn = ev.target.closest("[data-play-game]");
      if (playBtn) {
        playGameById(playBtn.getAttribute("data-play-game"));
        return;
      }

      const editBtn = ev.target.closest("[data-edit-game]");
      if (editBtn && state.overview) {
        const gid = editBtn.getAttribute("data-edit-game");
        const found = (state.overview.library.items || []).find(function (x) { return x.game_id === gid; });
        if (found) {
          document.getElementById("dialogGameTitle").textContent = "Oyunu Düzenle";
          document.getElementById("gameFormId").value = found.game_id;
          document.getElementById("gameFormTitle").value = found.title;
          document.getElementById("gameFormAppId").value = found.steam_app_id != null ? String(found.steam_app_id) : "";
          document.getElementById("gameFormTarget").value = found.moonlight_app || "Steam";
          document.getElementById("gameFormGenre").value = found.genre || "";
          document.getElementById("gameFormGb").value = found.estimated_install_gb != null ? String(found.estimated_install_gb) : "";
          document.getElementById("gameFormNotes").value = found.notes || "";
          document.getElementById("gameFormPinned").checked = Boolean(found.pinned);
          document.getElementById("gameDialog").showModal();
        }
        return;
      }

      const pinBtn = ev.target.closest("[data-pin-game]");
      if (pinBtn && state.overview) {
        const gid = pinBtn.getAttribute("data-pin-game");
        const found = (state.overview.library.items || []).find(function (x) { return x.game_id === gid; });
        if (found) {
          await api("/api/library", "POST", {
            game_id: found.game_id,
            title: found.title,
            steam_app_id: found.steam_app_id,
            moonlight_app: found.moonlight_app,
            genre: found.genre,
            estimated_install_gb: found.estimated_install_gb,
            pinned: !found.pinned,
            notes: found.notes || ""
          });
          refreshOverview(false);
        }
        return;
      }

      const delBtn = ev.target.closest("[data-delete-game]");
      if (delBtn) {
        const gid = delBtn.getAttribute("data-delete-game");
        const ok = await askConfirm({
          title: "Oyunu Kütüphaneden Kaldır",
          message: "Bu kart kütüphane görünümünden kaldırılacak (yerel kayıt dosyalarınız silinmez).",
          confirmLabel: "Kaldır",
          danger: true
        });
        if (ok) {
          await api("/api/library/delete", "POST", { game_id: gid });
          refreshOverview(false);
        }
        return;
      }

      const gpuLaunchBtn = ev.target.closest("[data-launch-gpu]");
      if (gpuLaunchBtn) {
        startRigFromPanel(gpuLaunchBtn.getAttribute("data-launch-gpu"));
        return;
      }

      const rbBtn = ev.target.closest("[data-rollback-id]");
      if (rbBtn) {
        const snapId = rbBtn.getAttribute("data-rollback-id");
        const ok = await askConfirm({
          title: "Kayıt Noktasına Geri Dön",
          message: snapId + " paketi aktif kayıt olarak işaretlenecek. Sonraki oyun bu kayıttan devam edecek.",
          confirmLabel: "Bu Kayda Dön",
          danger: false
        });
        if (ok) {
          try {
            await api("/api/saves/rollback", "POST", { snapshot_id: snapId });
            showToast("Aktif kayıt güncellendi: " + snapId);
            refreshOverview(false);
          } catch (err) {
            showToast("Geri alma hatası: " + err.message);
          }
        }
      }
    });

    // Library filter tabs
    document.querySelectorAll("[data-lib-filter]").forEach(function (tab) {
      tab.addEventListener("click", function () {
        state.libraryFilter = tab.getAttribute("data-lib-filter");
        document.querySelectorAll("[data-lib-filter]").forEach(function (t) {
          t.setAttribute("aria-selected", t === tab ? "true" : "false");
        });
        renderAll();
      });
    });

    // Quick Steam Big Picture CTA
    document.getElementById("btnQuickSteam").addEventListener("click", function () {
      playGameById("steam-big-picture");
    });

    // Steam Account Connect & Auto-Sync Dialog
    const steamDialog = document.getElementById("steamDialog");
    function populateSteamDialog() {
      const s = (state.overview && state.overview.steam) ? state.overview.steam : {};
      const box = document.getElementById("steamConnectedBox");
      if (s.connected) {
        box.style.display = "block";
        document.getElementById("steamConnectedName").textContent = s.persona_name || s.steam_id;
        document.getElementById("steamConnectedMeta").textContent =
          "SteamID: " + s.steam_id + " · " + (s.game_count || 0) + " oyun senkronlu";
        document.getElementById("steamIdentifierInput").value = s.profile_url || s.steam_id || "";
      } else {
        box.style.display = "none";
      }
      document.getElementById("steamApiKeyInput").value = "";
    }
    const openSteamBtn = document.getElementById("btnOpenSteamDialog");
    if (openSteamBtn && steamDialog) {
      openSteamBtn.addEventListener("click", function () {
        populateSteamDialog();
        steamDialog.showModal();
      });
      document.getElementById("btnCloseSteamDialog").addEventListener("click", function () { steamDialog.close(); });
      document.getElementById("btnCancelSteamDialog").addEventListener("click", function () { steamDialog.close(); });
      document.getElementById("btnSteamOpenId").addEventListener("click", async function () {
        const loginUrl = window.location.origin + "/api/steam/openid-start";
        try {
          await api("/api/system/open-url", "POST", { url: loginUrl });
          showToast("Tarayıcıda Steam giriş sayfası açıldı. Onayladıktan sonra kütüphane otomatik güncellenir.");
        } catch (err) {
          showToast("Steam giriş açılamadı: " + err.message);
        }
      });
      const getSteamKeyBtn = document.getElementById("btnGetSteamApiKey");
      if (getSteamKeyBtn) {
        getSteamKeyBtn.addEventListener("click", async function () {
          try {
            await api("/api/system/open-url", "POST", { url: "https://steamcommunity.com/dev/apikey" });
          } catch (err) {
            showToast("Tarayıcı açılamadı: " + err.message);
          }
        });
      }
      document.getElementById("btnSteamResync").addEventListener("click", async function () {
        const btn = document.getElementById("btnSteamResync");
        btn.disabled = true;
        try {
          const res = await api("/api/steam/sync", "POST", {});
          showToast(res.persona_name + ": " + res.imported_count + " Steam oyunu güncellendi.");
          await refreshOverview(false);
          populateSteamDialog();
        } catch (err) {
          showToast("Steam yenileme hatası: " + err.message);
        } finally {
          btn.disabled = false;
        }
      });
      document.getElementById("btnSteamDisconnect").addEventListener("click", async function () {
        try {
          await api("/api/steam/disconnect", "POST", {});
          showToast("Steam hesabı bağlantısı kesildi.");
          await refreshOverview(false);
          populateSteamDialog();
        } catch (err) {
          showToast("Hata: " + err.message);
        }
      });
      document.getElementById("steamSyncForm").addEventListener("submit", async function (ev) {
        ev.preventDefault();
        const btn = document.getElementById("btnSteamSyncSubmit");
        btn.disabled = true;
        try {
          const res = await api("/api/steam/sync", "POST", {
            identifier: document.getElementById("steamIdentifierInput").value.trim(),
            api_key: document.getElementById("steamApiKeyInput").value.trim()
          });
          steamDialog.close();
          showToast(res.persona_name + ": " + res.imported_count + " oyun kütüphaneye eklendi.");
          refreshOverview(false);
        } catch (err) {
          showToast("Steam senkron hatası: " + err.message);
        } finally {
          btn.disabled = false;
        }
      });
    }

    // Add / Edit Game Dialog
    const dialog = document.getElementById("gameDialog");
    document.getElementById("btnOpenAddGame").addEventListener("click", function () {
      document.getElementById("dialogGameTitle").textContent = "Kütüphaneye Oyun Ekle";
      document.getElementById("gameForm").reset();
      document.getElementById("gameFormId").value = "";
      document.getElementById("gameFormNotes").value = "";
      dialog.showModal();
    });
    document.getElementById("btnCloseGameDialog").addEventListener("click", function () { dialog.close(); });
    document.getElementById("btnCancelGameDialog").addEventListener("click", function () { dialog.close(); });
    document.getElementById("gameForm").addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const isEdit = Boolean(document.getElementById("gameFormId").value);
      try {
        await api("/api/library", "POST", {
          game_id: document.getElementById("gameFormId").value || null,
          title: document.getElementById("gameFormTitle").value,
          steam_app_id: document.getElementById("gameFormAppId").value || null,
          moonlight_app: document.getElementById("gameFormTarget").value,
          genre: document.getElementById("gameFormGenre").value || "Steam Proton",
          estimated_install_gb: document.getElementById("gameFormGb").value.trim()
            ? Number(document.getElementById("gameFormGb").value)
            : null,
          notes: document.getElementById("gameFormNotes").value.trim(),
          pinned: document.getElementById("gameFormPinned").checked
        });
        dialog.close();
        showToast(isEdit ? "Oyun güncellendi." : "Oyun kütüphaneye eklendi.");
        refreshOverview(false);
      } catch (err) {
        showToast("Hata: " + err.message);
      }
    });

    // Rig View Controls
    document.querySelectorAll("[data-launch-app]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        state.launchAppTarget = btn.getAttribute("data-launch-app");
        document.querySelectorAll("[data-launch-app]").forEach(function (b) {
          b.setAttribute("aria-pressed", b === btn ? "true" : "false");
        });
      });
    });
    document.getElementById("btnStartRigMain").addEventListener("click", function () { startRigFromPanel(null); });
    document.getElementById("btnRefreshRemote").addEventListener("click", function () {
      refreshOverview(true);
      showToast("RunPod durumu doğrulandı.");
    });
    document.getElementById("btnCopyEndpoint").addEventListener("click", function () {
      const text = document.getElementById("activeEndpointCode").textContent;
      if (text && text !== "-") {
        copyToClipboard(text);
        showToast("Bağlantı adresi kopyalandı: " + text);
      }
    });
    const copyPassBtn = document.getElementById("btnCopySunshinePass");
    if (copyPassBtn) {
      copyPassBtn.addEventListener("click", function () {
        const text = document.getElementById("activeSunshinePass").textContent;
        if (text && text !== "-") {
          copyToClipboard(text);
          showToast("Sunshine şifresi panoya kopyalandı.");
        }
      });
    }
    document.getElementById("linkSunshineWeb").addEventListener("click", function (ev) {
      const href = ev.currentTarget.getAttribute("href");
      if (href && href.indexOf("http") === 0) {
        ev.preventDefault();
        api("/api/system/open-url", "POST", { url: href }).catch(function () {
          window.open(href, "_blank", "noopener");
        });
      }
    });
    document.getElementById("btnTakeCheckpoint").addEventListener("click", function () {
      const note = document.getElementById("checkpointNoteInput").value.trim() || "manuel-checkpoint";
      requestCheckpoint(note);
    });
    document.getElementById("btnConnectMoonlight").addEventListener("click", function () { openMoonlightClient(false); });
    document.getElementById("btnPairMoonlight").addEventListener("click", function () { openMoonlightClient(true); });
    document.getElementById("btnShutdownRig").addEventListener("click", function () { requestShutdown(false); });

    // GPU Market Controls
    document.getElementById("btnReloadGpus").addEventListener("click", loadGpus);
    document.getElementById("gpuSortSelect").addEventListener("change", function (ev) {
      state.gpuSort = ev.target.value;
      renderGpuTable();
    });
    document.querySelectorAll("[data-gpu-tab]").forEach(function (tab) {
      tab.addEventListener("click", function () {
        state.gpuTab = tab.getAttribute("data-gpu-tab");
        document.querySelectorAll("[data-gpu-tab]").forEach(function (t) {
          t.setAttribute("aria-selected", t === tab ? "true" : "false");
        });
        renderGpuTable();
      });
    });

    // Saves & Orphans
    document.getElementById("btnScanOrphans").addEventListener("click", scanOrphans);

    // Quick In-App Onboarding Form
    const obImgInput = document.getElementById("onboardDockerImage");
    obImgInput.addEventListener("input", function () { obImgInput.dataset.touched = "1"; });
    document.getElementById("quickOnboardForm").addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const apiKey = document.getElementById("onboardApiKey").value.trim();
      const dockerImg = obImgInput.value.trim();
      const providerPatch = {};
      if (apiKey) providerPatch.api_key = apiKey;
      if (dockerImg) providerPatch.docker_image = dockerImg;
      try {
        await api("/api/config", "POST", { provider: providerPatch });
        document.getElementById("onboardApiKey").value = "";
        showToast("Bulut bağlantı bilgileriniz kaydedildi!");
        if (apiKey) {
          verifyRunPodApi(apiKey);
        } else {
          refreshOverview(false);
        }
      } catch (err) {
        showToast("Kayıt hatası: " + err.message);
      }
    });

    // Settings
    const verifyBtn = document.getElementById("btnVerifyApi");
    if (verifyBtn) {
      verifyBtn.addEventListener("click", function () {
        const pendingKey = document.getElementById("cfgApiKey").value.trim();
        verifyRunPodApi(pendingKey || null);
      });
    }
    document.getElementById("settingsForm").addEventListener("submit", saveSettingsForm);
    document.getElementById("btnSaveSettingsTop").addEventListener("click", saveSettingsForm);
    document.getElementById("cfgMaxPrice").addEventListener("input", updateSettingsPreviews);
    document.getElementById("cfgBitrate").addEventListener("input", updateSettingsPreviews);
  }

  /* ---------- Init ---------- */
  initCustomSelects();
  bindEvents();
  const initialHash = window.location.hash.replace(/^#/, "");
  if (initialHash) {
    setRoute(initialHash, false);
  }
  refreshOverview(true);
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) {
      refreshOverview(false);
    }
  });
  setInterval(updateLiveTickers, 1000);
})();
