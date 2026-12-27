"use strict";

const editor = document.querySelector("#policy-editor");
const rules = document.querySelector("#policy-rules");
const total = document.querySelector("#id_rules-TOTAL_FORMS");

function showChanges() {
    document.querySelector("#policy-summary").hidden = true;
    document.querySelector("#policy-dirty").hidden = false;
}

function enableScopeSearch(input) {
    const list = input.nextElementSibling;
    const items = Array.from(list.children);
    const message = document.createElement("p");
    message.setAttribute("role", "status");
    input.after(message);
    input.hidden = false;

    function filter() {
        const query = input.value.trim().toLowerCase();
        const matches = items.filter(item => item.textContent.toLowerCase().includes(query));
        message.textContent = query && !matches.length ? "Совпадений нет" : "";
        if (list instanceof HTMLSelectElement) {
            // Keep the selection in the form even if it does not match the query.
            const selected = list.selectedOptions[0] || items[0];
            const visible = matches.includes(selected) ? matches : [selected, ...matches];
            list.replaceChildren(...visible);
            selected.selected = true;
            list.size = query ? Math.max(2, Math.min(6, visible.length)) : 1;
        } else {
            // Checked exclusions must still be submitted while filtered out.
            const visible = new Set(matches);
            for (const item of items) item.hidden = !visible.has(item);
        }
    }

    input.addEventListener("input", filter);
    input.addEventListener("keydown", event => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        if (list instanceof HTMLSelectElement) list.focus();
        else list.querySelector("label:not([hidden]) input")?.focus();
    });
    if (list instanceof HTMLSelectElement) {
        list.addEventListener("change", () => {
            if (!input.value) return;
            input.value = "";
            filter();
        });
    }
}

function showConditions(rule) {
    const selected = Array.from(rule.querySelectorAll('[name$="-operations"]:checked'), field => field.value);
    for (const condition of rule.querySelectorAll("[data-actions]")) {
        const active = condition.dataset.actions.split(" ").some(key => selected.includes(key));
        const field = condition.querySelector('select, input[name]:not([type="checkbox"])');
        const any = condition.querySelector('[type="checkbox"]');
        condition.hidden = !active && !field.value && !any?.checked;
        field.disabled = Boolean(any?.checked);
        const search = condition.querySelector(".scope-filter");
        if (search) search.disabled = field.disabled;
    }
}

function validateRule(rule) {
    if (rule.querySelector('[name$="-DELETE"]').checked) return true;
    const scope = rule.querySelector('[name$="-location"]');
    const action = rule.querySelector('[name$="-operations"]:checked');
    if (scope.value && action) return true;
    const hasCondition = Array.from(rule.querySelectorAll(".condition [name]")).some(
        field => field.type === "checkbox" ? field.checked : field.value.trim()
    );
    if (!scope.value && !action && !hasCondition) return true;

    scope.setCustomValidity(scope.value ? "Выберите хотя бы одно действие." : "Выберите область правила.");
    scope.reportValidity();
    scope.setCustomValidity("");
    return false;
}

editor.querySelectorAll(".scope-filter").forEach(enableScopeSearch);
rules.querySelectorAll(".policy-rule").forEach(showConditions);
rules.addEventListener("change", event => showConditions(event.target.closest(".policy-rule")));
editor.addEventListener("input", event => {
    if (event.target.name) showChanges();
});

document.querySelector("#add-rule").addEventListener("click", () => {
    const index = Number(total.value);
    const rule = document.querySelector("#empty-rule").content.firstElementChild.cloneNode(true);
    for (const field of rule.querySelectorAll("[id], [name], [for]")) {
        for (const attribute of ["id", "name", "for"]) {
            if (field.hasAttribute(attribute)) {
                field.setAttribute(attribute, field.getAttribute(attribute).replace("__prefix__", index));
            }
        }
    }
    rule.querySelector(".rule-number").textContent = index + 1;
    rules.append(rule);
    total.value = index + 1;
    rule.querySelectorAll(".scope-filter").forEach(enableScopeSearch);
    showConditions(rule);
    rule.querySelector(".scope-filter, select").focus();
});

editor.addEventListener("submit", event => {
    if (editor.hasAttribute("aria-busy") || !Array.from(rules.children).every(validateRule)) {
        event.preventDefault();
        return;
    }
    // The clicked button must remain enabled so its intent is submitted.
    editor.setAttribute("aria-busy", "true");
});
window.addEventListener("pageshow", () => editor.removeAttribute("aria-busy"));
