(function () {
    "use strict";

    if (document.body && document.body.dataset.reduceMotion === "true") {
        document.documentElement.classList.add("reduce-motion");
    }

    var status = document.querySelector("[data-app-status]");

    function announce(message) {
        if (!status) return;
        status.textContent = "";
        window.requestAnimationFrame(function () {
            status.textContent = message;
        });
    }

    document.querySelectorAll(".flashes").forEach(function (messages) {
        var hasError = messages.querySelector(".error, .danger");
        messages.setAttribute("role", hasError ? "alert" : "status");
        messages.setAttribute("aria-live", hasError ? "assertive" : "polite");
    });

    document.querySelectorAll("form:not([data-no-loading])").forEach(function (form) {
        form.addEventListener("submit", function (event) {
            if (form.dataset.submitting === "true") {
                event.preventDefault();
                return;
            }

            form.dataset.submitting = "true";
            form.setAttribute("aria-busy", "true");
            var submit = form.querySelector("button[type=submit], input[type=submit]");
            if (submit) {
                submit.disabled = true;
                submit.dataset.originalLabel = submit.value || submit.textContent;
                if (submit.tagName === "INPUT") {
                    submit.value = "Working...";
                } else {
                    submit.textContent = "Working...";
                }
            }
            announce("Working. Please wait for confirmation.");
        });
    });

    // Confirmation prompts use event delegation so forms loaded later (for
    // example task panels fetched into a workspace) and keyboard submits are
    // covered too. Submit buttons are checked on the form submit event; any
    // other control (link/button) is checked on click.
    document.addEventListener("click", function (event) {
        var control = event.target.closest ? event.target.closest("[data-confirm]") : null;
        if (!control) return;
        // Submit buttons are confirmed on the form's submit event instead.
        var isSubmit = (control.matches && control.matches("button[type=submit], input[type=submit]")) ||
            (control.tagName === "BUTTON" && !control.getAttribute("type") && control.form);
        if (isSubmit) return;
        if (!window.confirm(control.dataset.confirm)) {
            event.preventDefault();
            event.stopPropagation();
        }
    });

    document.addEventListener("submit", function (event) {
        var form = event.target;
        if (!form || !form.matches) return;
        var submitter = event.submitter || null;
        var message = (submitter && submitter.dataset && submitter.dataset.confirm) ||
            (form.dataset && form.dataset.confirm);
        if (!message && !submitter) {
            // Enter-key submits in older browsers may not expose a submitter.
            var fallback = form.querySelector("button[type=submit][data-confirm], input[type=submit][data-confirm]");
            if (fallback) message = fallback.dataset.confirm;
        }
        if (message && !window.confirm(message)) {
            event.preventDefault();
            event.stopImmediatePropagation();
        }
    }, true);

    document.querySelectorAll("[data-profile-trigger]").forEach(function (trigger) {
        trigger.setAttribute("aria-expanded", "false");
        trigger.setAttribute("aria-haspopup", "menu");
        trigger.addEventListener("click", function () {
            trigger.setAttribute("aria-expanded", String(trigger.getAttribute("aria-expanded") !== "true"));
        });
    });

    document.querySelectorAll("[data-nav-toggle]").forEach(function (toggle) {
        toggle.addEventListener("click", function () {
            toggle.setAttribute("aria-label", toggle.getAttribute("aria-expanded") === "true" ? "Close menu" : "Open menu");
        });
    });
})();
