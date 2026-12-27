"use strict";

function showFeedback(message) {
    const feedback = document.getElementById("feedback");
    feedback.textContent = message;
    clearTimeout(showFeedback.timer);
    showFeedback.timer = setTimeout(() => { feedback.textContent = ""; }, 2600);
}

for (const button of document.querySelectorAll("[data-copy]")) {
    button.addEventListener("click", async () => {
        const input = document.getElementById(button.dataset.copy);
        try {
            await navigator.clipboard.writeText(input.value);
            showFeedback("Скопировано");
        } catch {
            input.focus();
            input.select();
            showFeedback("Не удалось скопировать. Скопируйте значение вручную.");
        }
    });
}

for (const button of document.querySelectorAll("[data-reveal]")) {
    const input = document.getElementById(button.dataset.reveal);
    button.addEventListener("click", () => {
        const masked = input.type === "password";
        input.type = masked ? "text" : "password";
        button.setAttribute("aria-label", masked ? "Скрыть токен" : "Показать токен");
        button.setAttribute("aria-pressed", String(masked));
    });
}

for (const form of document.querySelectorAll("[data-confirm]")) {
    form.addEventListener("submit", event => {
        if (!window.confirm(form.dataset.confirm)) event.preventDefault();
        form.closest("details").open = false;
    });
}

document.addEventListener("click", event => {
    for (const menu of document.querySelectorAll(".menu[open]")) {
        if (!menu.contains(event.target)) menu.open = false;
    }
});
document.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    for (const menu of document.querySelectorAll(".menu[open]")) {
        menu.open = false;
        menu.querySelector("summary").focus();
    }
});

for (const select of document.querySelectorAll("[data-submit]")) {
    select.addEventListener("change", () => select.form.requestSubmit());
}

for (const input of document.querySelectorAll("[data-filter]")) {
    const items = document.querySelectorAll("[data-item]");
    input.closest("label").hidden = false;
    input.addEventListener("input", () => {
        const query = input.value.trim().toLowerCase();
        let visible = 0;
        for (const item of items) {
            item.hidden = !item.firstElementChild.textContent.toLowerCase().includes(query);
            if (!item.hidden) visible++;
        }
        document.getElementById("no-results").hidden = visible > 0;
    });
}

const dateFormat = new Intl.DateTimeFormat("ru-RU", {dateStyle: "short", timeStyle: "medium"});
for (const time of document.querySelectorAll("time[datetime]")) {
    time.title = time.textContent;
    time.textContent = dateFormat.format(new Date(time.dateTime));
}
