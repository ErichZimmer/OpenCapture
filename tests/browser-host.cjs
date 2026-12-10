const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const path = require('node:path');
const {createInterface} = require('node:readline');

const root = path.resolve(__dirname, '..');
const python = process.env.OPENCAPTURE_PYTHON ?? 'python';

async function startHost(projects, demo = true, inventoryFile = '') {
    const script = [
        'import json, logging, sys, threading',
        'from werkzeug.serving import make_server',
        'from pathlib import Path',
        'from opencapture.app import create_app',
        'from tests.fixtures.projects import open_examples, simulated_app',
        'from opencapture.user_state import UserState',
        'logging.getLogger("werkzeug").setLevel(logging.WARNING)',
        'class TestInventory:',
        '    def snapshot(self, refresh=False):',
        '        self.latest = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8"))',
        '        if self.latest is None:',
        '            return {"devices": [], "cameraDevices": [], "issues": ["Host busy"]}',
        '        return self.latest',
        'demo = sys.argv[2] == "demo"',
        'projects = Path(sys.argv[1])',
        'if demo:',
        '    app = simulated_app(projects, profile_root=projects / ".profiles")',
        '    client = app.test_client()',
        '    if not client.get("/api/projects").json["projects"]:',
        '        open_examples(client, projects, "jet-experiment", "wake-experiment")',
        'else:',
        '    state = UserState(projects / ".host")',
        '    app = create_app(projects, profile_root=projects / ".profiles", user_state=state,',
        '                     inventory=TestInventory() if sys.argv[3] else None)',
        'server = make_server("127.0.0.1", 0, app)',
        'threading.Thread(target=server.serve_forever, daemon=True).start()',
        'print(server.server_port, flush=True)',
        'sys.stdin.buffer.read(1)',
        'server.shutdown()',
        'server.server_close()'
    ].join('\n');
    const child = spawn(
        python,
        ['-u', '-c', script, projects, demo ? 'demo' : 'live', inventoryFile],
        {
            cwd: root,
            stdio: ['pipe', 'pipe', 'inherit'],
            windowsHide: true
        }
    );
    const lines = createInterface({input: child.stdout});
    const exited = new Promise(
        function observeExit(resolve) {
            child.once('exit', resolve);
        }
    );
    try {
        const port = await new Promise(
            function waitForPort(resolve, reject) {
                lines.once('line', resolve);
                child.once('error', reject);
                child.once(
                    'exit',
                    function rejectEarlyExit(code) {
                        reject(new Error(`Flask exited before announcing its port (${code}).`));
                    }
                );
            }
        );
        assert.match(port, /^\d+$/);
        return {
            url: `http://127.0.0.1:${port}`,
            stop: async function stopHost() {
                child.stdin.end();
                await exited;
            }
        };
    } catch (error) {
        child.stdin.end();
        throw error;
    } finally {
        lines.close();
    }
}

async function openMenuCommand(page, menu, command) {
    await page.getByRole(
        'button',
        {
            name: menu,
            exact: true
        }
    ).click();
    await page.getByRole(
        'menuitem',
        {
            name: command,
            exact: true
        }
    ).click();
}

async function stubFolderPicker(page, purpose, selection) {
    await page.route(
        '**/api/folders/pick',
        async function startNativePicker(route) {
            const ticket = route.request().postDataJSON();
            assert.equal(ticket.purpose, purpose);
            assert.equal(Object.hasOwn(ticket, 'initial'), false);
            await page.route(
                '**/api/folders/pick/' + ticket.id,
                async function finishNativePicker(result) {
                    await result.fulfill({json: {pending: false, path: selection}});
                },
                {times: 1}
            );
            await route.fulfill({json: {id: ticket.id}});
        },
        {times: 1}
    );
}

module.exports = {
    stubFolderPicker,
    startHost,
    openMenuCommand
};
