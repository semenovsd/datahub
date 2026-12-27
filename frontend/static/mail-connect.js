"use strict";

function enableMailPopups() {
    if (!window.BroadcastChannel || !window.crypto?.randomUUID) return;

    const receipt = document.querySelector("[data-mail-return]");
    if (receipt) {
        const cabinet = new BroadcastChannel(receipt.dataset.mailReturn);
        cabinet.onmessage = ({data}) => {
            if (data === "received") {
                cabinet.close();
                window.close();
            }
        };
        cabinet.postMessage("finished");
        return;
    }

    const links = document.querySelectorAll("[data-mail-connect]");
    if (!links.length) return;
    const windowId = crypto.randomUUID();
    const cabinet = new BroadcastChannel(windowId);
    cabinet.onmessage = ({data}) => {
        if (data === "finished") {
            cabinet.postMessage("received");
            window.location.reload();
        }
    };

    for (const link of links) {
        link.addEventListener("click", (event) => {
            if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            const popup = window.open("about:blank", "_blank", "popup,width=520,height=680");
            if (!popup) return;

            // The provider must never have a reference to the cabinet window.
            popup.opener = null;
            const consent = new URL(link.href);
            consent.searchParams.set("popup", windowId);
            popup.location.replace(consent.href);
            event.preventDefault();
        });
    }
}

enableMailPopups();
