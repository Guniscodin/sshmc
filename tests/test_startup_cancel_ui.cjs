// Run with node --test tests/test_startup_cancel_ui.cjs. No browser or network required.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function dashboard() {
    const events = [];
    const listeners = new Map();
    const refreshes = [];
    const context = vm.createContext({
        window: { matchMedia() { return { matches: false }; }, sshmc: { on() {}, emit(name, detail) { events.push({ name, detail }); } } },
        document: { body: { addEventListener(name, callback) { listeners.set(name, callback); } } },
        localStorage: { getItem() { return null; } },
        htmx: { trigger(...args) { refreshes.push(args); } },
    });
    for (const name of ['dashboard_common.js', 'panel.js']) {
        vm.runInContext(readFileSync(path.join(__dirname, '../src/mcpanel/web/static/js', name), 'utf8'), context);
    }
    return { context, events, listeners, refreshes };
}

for (const ok of [false, true]) {
    test(`download prompt cancellation response success=${ok}`, async () => {
        const view = dashboard();
        const message = 'Process exit could not be confirmed. Use Stop to retry.';
        view.context.fetch = async () => ({
            ok, status: ok ? 200 : 409,
            json: async () => ({ detail: message }),
        });
        const panel = vm.runInContext('panelApp()', view.context);
        panel.modDownloadFailure = { profile_id: 'fixture' };
        panel.modDownloadPromptOpen = true;
        panel.modDownloadWorkflow = true;
        await panel.cancelModDownloadStartup();
        const toast = view.events.find(event => event.name === 'toast').detail;
        assert.equal(toast.type, ok ? 'warning' : 'error');
        assert.equal(panel.modDownloadPromptOpen, !ok);
        assert.equal(panel.isResolvingModFailure, false);
        if (!ok) {
            assert.equal(toast.message, message);
            assert.equal(view.refreshes.length, 0);
        } else {
            assert.match(toast.message, /Startup stopped/);
        }
    });

    test(`HTMX card cancellation response success=${ok}`, async () => {
        const view = dashboard();
        const message = 'Process exit could not be confirmed. Use Stop to retry.';
        await view.listeners.get('htmx:afterRequest')({
            detail: {
                successful: ok,
                pathInfo: { requestPath: '/api/lifecycle/fixture/cancel-start' },
                xhr: { status: ok ? 200 : 409, responseText: JSON.stringify({ detail: message }) },
            },
        });
        // Generic failure rendering resolves its response-message promise asynchronously.
        await new Promise(resolve => setImmediate(resolve));
        const toast = view.events.find(event => event.name === 'toast').detail;
        assert.equal(toast.type, ok ? 'warning' : 'error');
        if (!ok) assert.equal(toast.message, message);
        else assert.match(toast.message, /Startup cancelled/);
    });
}
