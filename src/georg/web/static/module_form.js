/* SPDX-License-Identifier: AGPL-3.0-only */
/* Interactive behavior for the module configuration form: provider-conditional
   fields, color picker sync, and validation-error swaps. */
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

  function init() {
    wireConditionalFields();
    wireColorPickers();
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
