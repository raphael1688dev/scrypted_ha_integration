// Keeps this browser's session for the Scrypted proxy alive. The panel iframe,
// the camera card, the NVR cards and their media are fetched by the browser,
// which can't send Home Assistant's bearer token, so an authenticated call
// sets an HttpOnly cookie that the proxy accepts instead (see
// http.ScryptedSessions). It expires after 15 minutes unless refreshed.
//
// Home Assistant keeps these sessions in memory, so a restart drops them while
// the page keeps a cookie that no longer counts. The page notices nothing but
// its websocket reconnecting, so that reconnect renews the session too, and
// keeps trying until the integration is back up to issue one.
//
// Each entry serves this module from its own URL, so a page can hold several
// copies of it; the state lives on window so they share one session.
const REFRESH_MS = 5 * 60 * 1000;
// After a reconnect the integration may still be starting: its session
// endpoint answers 404 until then. Retried on this schedule, then left to the
// timer and to the next caller.
const RECONNECT_RETRY_MS = [2000, 5000, 10000, 20000, 30000, 60000];

async function homeAssistant() {
    for (;;) {
        const hass = document.querySelector("home-assistant")?.hass;
        if (hass?.callApi) return hass;
        await new Promise((resolve) => setTimeout(resolve, 100));
    }
}

function refresh(state, hass) {
    state.ready = (async () => {
        await (hass ?? (await homeAssistant())).callApi("POST", "__DOMAIN___session");
    })().catch((err) => {
        // Let the next caller try again rather than reuse the failure.
        state.ready = undefined;
        throw err;
    });
    return state.ready;
}

async function renewAfterReconnect(state) {
    // A newer reconnect supersedes this one's retries.
    const attempt = (state.reconnects = (state.reconnects ?? 0) + 1);
    for (const delay of [0, ...RECONNECT_RETRY_MS]) {
        if (delay) await new Promise((resolve) => setTimeout(resolve, delay));
        if (state.reconnects !== attempt) return;
        try {
            await refresh(state);
            return;
        } catch {
            // Home Assistant is up but the integration may not be yet.
        }
    }
}

function watchReconnects(state, hass) {
    if (state.connection) return;
    const connection = hass?.connection;
    if (!connection?.addEventListener) return;
    state.connection = connection;
    // "ready" fires on every reconnect of the frontend's websocket, which is
    // also how a page sees Home Assistant come back from a restart.
    connection.addEventListener("ready", () => renewAfterReconnect(state));
}

export function ensureSession(hass) {
    const state = (window.__scryptedProxySession ??= {});
    if (!state.timer) {
        state.timer = setInterval(() => refresh(state).catch(() => {}), REFRESH_MS);
        // Timers stall while a phone sleeps; the session may have lapsed.
        document.addEventListener("visibilitychange", () => {
            if (document.visibilityState === "visible")
                refresh(state).catch(() => {});
        });
    }
    if (hass) watchReconnects(state, hass);
    else homeAssistant().then((found) => watchReconnects(state, found));
    return state.ready ?? refresh(state, hass);
}
