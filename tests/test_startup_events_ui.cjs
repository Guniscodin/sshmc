// Exercise the real heartbeat poller with responses and timers replaced.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

for (const [severity, message, expected] of [
    ['error', 'Minecraft exited before becoming ready.', 'error'],
    ['warning', 'Lookup failed; cached metadata is available.', 'warning'],
    ['info', 'Preparation complete.', 'info'],
    [undefined, 'Unknown startup exit.', 'error'],
    ['unexpected', 'Unknown startup exit.', 'error'],
]) {
    test(`heartbeat severity ${severity} renders as ${expected}`, async () => {
        const events = [];
        const refreshes = [];
        const context = vm.createContext({
            document: { hidden: false, readyState: 'loading', addEventListener() {} },
            window: {
                sshmc: {
                    state: { activeTab: 'profiles' },
                    emit(name, detail) { events.push({ name, detail }); },
                },
            },
            fetch: async () => ({
                ok: true, status: 200,
                json: async () => ({
                    statuses: {}, total_count: 0, running_count: 0,
                    events: [{ profile_name: 'Fixture', severity, phase: 'startup', message }],
                }),
            }),
            htmx: { trigger(...args) { refreshes.push(args); } },
            setTimeout() { return 1; },
            clearTimeout() {},
        });
        vm.runInContext(readFileSync(path.join(__dirname, '../src/mcpanel/web/static/js/poller.js'), 'utf8'), context);
        context.window.sshmc.poller.triggerImmediate();
        await new Promise(resolve => setImmediate(resolve));
        const toast = events.find(event => event.name === 'toast').detail;
        assert.equal(toast.type, expected);
        assert.equal(toast.message, 'Fixture: ' + message);
        assert.equal(refreshes.length, 2);
    });
}
