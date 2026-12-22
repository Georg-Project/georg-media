/* SPDX-License-Identifier: AGPL-3.0-only */
/* Interactive behavior for the module configuration form: provider-conditional
   fields, color picker sync, validation-error swaps, and brand discovery. */
(function () {
  "use strict";

  // htmx skips swaps for error statuses by default; validation errors re-render
  // the form fragment at 400 and must still swap in.
  document.addEventListener("htmx:beforeSwap", function (event) {
    if (event.detail.xhr && event.detail.xhr.status === 400 && event.detail.target && event.detail.target.id === "module-form-wrapper") {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });

  function row(name) {
    return document.querySelector('tr[data-field="' + name + '"]');
  }

  function fieldValue(name) {
    var input = document.getElementById("f-" + name);
    return input ? input.value : "";
  }

  // Rows hidden by provider rules are also disabled: a disabled input is never
  // submitted, so stale values (an old endpoint, a CloudFront id) cannot shadow the
  // new provider's setup or keep triggering invalidations.
  function setVisible(name, visible) {
    var el = row(name);
    if (!el) return;
    el.style.display = visible ? "" : "none";
    el.querySelectorAll("input, select, textarea").forEach(function (input) {
      input.disabled = !visible;
    });
  }

  function setSelectValue(name, value) {
    var input = document.getElementById("f-" + name);
    if (input && input.tagName === "SELECT") input.value = value;
  }

  var RULES = {
    r2: { hide: ["region", "cloudfront_distribution_id", "addressing_style", "auth_mode"], authMode: "access_key" },
    aws: { hide: ["endpoint_url"], authMode: null },
    backblaze: { hide: ["cloudfront_distribution_id", "auth_mode"], authMode: "access_key" },
    minio: { hide: ["cloudfront_distribution_id", "auth_mode"], authMode: "access_key" },
    custom: { hide: [], authMode: null }
  };
  var CONDITIONAL = ["region", "endpoint_url", "cloudfront_distribution_id", "addressing_style", "auth_mode"];

  function applyProviderRules() {
    var provider = fieldValue("provider") || "custom";
    var rule = RULES[provider] || RULES.custom;
    CONDITIONAL.forEach(function (name) {
      setVisible(name, rule.hide.indexOf(name) === -1);
    });
    if (rule.authMode) setSelectValue("auth_mode", rule.authMode);
    applyAuthModeRules();
  }

  function applyAuthModeRules() {
    var mode = fieldValue("auth_mode");
    var provider = fieldValue("provider") || "custom";
    var needsKeys = mode !== "instance_role" || ["r2", "backblaze", "minio"].indexOf(provider) !== -1;
    setVisible("access_key_id", needsKeys);
    setVisible("secret_access_key", needsKeys);
  }

  function wireConditionalFields() {
    var providerInput = document.getElementById("f-provider");
    if (!providerInput) return;
    providerInput.addEventListener("change", applyProviderRules);
    var authInput = document.getElementById("f-auth_mode");
    if (authInput) authInput.addEventListener("change", applyAuthModeRules);
    applyProviderRules();
  }

  function wireColorPickers() {
    document.querySelectorAll("input.color-picker").forEach(function (picker) {
      var text = document.getElementById(picker.dataset.for);
      if (!text) return;
      picker.addEventListener("input", function () { text.value = picker.value; });
      text.addEventListener("input", function () {
        if (/^#[0-9a-fA-F]{6}$/.test(text.value)) picker.value = text.value;
      });
    });
  }

  function wireDiscoverBrand() {
    var button = document.getElementById("discover-brand-btn");
    if (!button) return;
    button.addEventListener("click", function () {
      var urlInput = document.getElementById(button.dataset.urlInput || "f-church_url");
      var result = document.getElementById("discover-brand-result");
      var tokenInput = document.querySelector('input[name="csrf_token"]');
      if (!urlInput || !urlInput.value.trim()) {
        if (result) result.textContent = "Enter a church website URL first.";
        return;
      }
      button.disabled = true;
      if (result) result.textContent = "Looking up website…";
      var body = new URLSearchParams();
      body.set("url", urlInput.value.trim());
      if (tokenInput) body.set("csrf_token", tokenInput.value);
      fetch("/admin/inputs-outputs/discover-brand", {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: body.toString()
      }).then(function (response) {
        if (!response.ok) {
          return response.text().then(function (text) {
            throw new Error(text || "Could not read brand hints from that page.");
          });
        }
        return response.json();
      }).then(function (hints) {
        var applied = [];
        if (hints.church_name) {
          var churchInput = document.getElementById("f-church_name");
          if (churchInput && !churchInput.value) { churchInput.value = hints.church_name; applied.push("church name"); }
        }
        if (hints.archive_title) {
          var titleInput = document.getElementById("f-archive_title");
          if (titleInput && !titleInput.value) { titleInput.value = hints.archive_title; applied.push("archive title"); }
        }
        if (hints.accent) {
          var accentInput = document.getElementById("f-accent");
          if (accentInput && !accentInput.value) {
            accentInput.value = hints.accent;
            accentInput.dispatchEvent(new Event("input"));
            applied.push("accent color");
          }
        }
        if (result) {
          result.textContent = applied.length
            ? "Filled: " + applied.join(", ") + ". Empty fields only — nothing was overwritten."
            : (hints.messages && hints.messages[0]) || "No empty fields to fill; nothing was overwritten.";
        }
      }).catch(function (error) {
        if (result) result.textContent = error.message || "Could not reach the website.";
      }).finally(function () {
        button.disabled = false;
      });
    });
  }

  function init() {
    wireConditionalFields();
    wireColorPickers();
    wireDiscoverBrand();
  }

  // The form fragment swaps in via htmx on validation errors; re-wire afterwards.
  document.addEventListener("htmx:afterSwap", function (event) {
    if (event.detail.target && event.detail.target.id === "module-form-wrapper") init();
  });
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
