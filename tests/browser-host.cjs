const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const path = require('node:path');
const {createInterface} = require('node:readline');

const root = path.resolve(__dirname, '..');
const python = process.env.OPENCAPTURE_PYTHON ?? 'python';

async function startHost(projects) {
    const script = [
        'import logging, sys, threading',
        'from werkzeug.serving import make_server',
        'from opencapture.app import create_app',
        'logging.getLogger("werkzeug").setLevel(logging.WARNING)',
        'server = make_server("127.0.0.1", 0, create_app(sys.argv[1]))',
        'threading.Thread(target=server.serve_forever, daemon=True).start()',
        'print(server.server_port, flush=True)',
        'sys.stdin.buffer.read(1)',
        'server.shutdown()',
        'server.server_close()'
    ].join('\n');
    const child = spawn(
        python,
        ['-u', '-c', script, projects],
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

module.exports = {
    startHost,
    openMenuCommand
};
