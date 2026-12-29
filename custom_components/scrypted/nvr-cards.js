// Lovelace resource for the Scrypted NVR cards. Their script and stylesheet
// come through the proxy, which needs a session first, so this loads them
// once it has one rather than having Home Assistant load them directly.
//
// Loading can fail while Home Assistant restarts: the session endpoint is not
// up yet, or the old session is gone and the script answers 401. A failed
// top-level await would leave this module failed for the page's lifetime, and
// the browser would never evaluate it again, so the cards stayed undefined
// until a full reload. Instead it keeps trying in the background, with a fresh
// URL for each attempt because a browser also caches a module import that
// failed.
import { ensureSession } from "./session.js";

const assets = new URL("endpoint/@scrypted/nvr/assets/", import.meta.url);
const RETRY_MS = [2000, 5000, 10000, 20000, 30000, 60000];

async function loadCards() {
    for (let attempt = 0; ; attempt++) {
        // Another Scrypted entry's copy of this module got here first. A
        // second script would fail to define the same elements, every time.
        if (customElements.get("scrypted-nvr-camera")) return;
        try {
            await ensureSession();
            const script = new URL("web-components.js", assets);
            if (attempt) script.searchParams.set("retry", String(attempt));
            await import(script.href);
            return;
        } catch (err) {
            const delay = RETRY_MS[Math.min(attempt, RETRY_MS.length - 1)];
            console.warn(
                `Scrypted: could not load the NVR cards, retrying in ${delay / 1000}s`,
                err
            );
            await new Promise((resolve) => setTimeout(resolve, delay));
        }
    }
}

const stylesheet = document.createElement("link");
stylesheet.rel = "stylesheet";
stylesheet.href = new URL("web-components.css", assets).href;
// A stylesheet that failed (a 401 during a restart) is fetched again once the
// cards have loaded, so they never render unstyled.
stylesheet.addEventListener("error", () => {
    stylesheet.dataset.failed = "true";
});
document.head.appendChild(stylesheet);

loadCards().then(() => {
    if (stylesheet.dataset.failed) {
        const css = new URL("web-components.css", assets);
        css.searchParams.set("retry", String(Date.now()));
        stylesheet.href = css.href;
    }
});
