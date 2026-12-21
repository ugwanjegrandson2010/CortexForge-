#!/usr/bin/env node
/*
 * CDP browser flow runner: drives Chrome/Chromium/Brave over the DevTools
 * protocol and executes a small JSON flow. No npm dependencies; Node 22+
 * provides the global WebSocket/fetch implementations used here.
 *
 * Usage:
 *   node cdp_flow.js --url http://127.0.0.1:8731 \
 *     --flow flow.json --out report.json --shots shots/
 *
 * Flow schema:
 * {
 *   "start": "/",
 *   "timeout_ms": 145000,
 *   "fail_on_page_error": true,
 *   "fail_on_console_error": false,
 *   "fail_on_failed_request": false,
 *   "steps": [
 *     {"action": "goto", "value": "/"},
 *     {"action": "click_text", "value": "Create Account"},
 *     {"action": "fill", "selector": "#reg-email", "value": "a@example.com"},
 *     {"action": "click", "selector": "#register-btn"},
 *     {"action": "wait_for_text", "text": "account created", "timeout_ms": 10000},
 *     {"action": "screenshot", "value": "created.png"}
 *   ]
 * }
 */
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const net = require('net');
const { spawn } = require('child_process');

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const item = argv[i];
    if (!item.startsWith('--')) continue;
    const key = item.slice(2);
    const next = argv[i + 1];
    if (next === undefined || next.startsWith('--')) out[key] = true;
    else { out[key] = next; i++; }
  }
  return out;
}

function httpJson(url, method = 'GET', body = null, timeoutMs = 3000) {
  return new Promise((resolve, reject) => {
    const data = body === null ? null : JSON.stringify(body);
    const req = http.request(url, {
      method,
      headers: data ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {},
    }, (res) => {
      let chunks = '';
      res.on('data', (chunk) => (chunks += chunk));
      res.on('end', () => {
        if (res.statusCode >= 200 && res.statusCode < 300) {
          try { resolve(JSON.parse(chunks)); } catch (e) { reject(new Error(`invalid JSON from ${url}: ${chunks}`)); }
        } else {
          reject(new Error(`${method} ${url} -> ${res.statusCode}: ${chunks}`));
        }
      });
    });
    req.on('error', reject);
    req.setTimeout(timeoutMs, () => req.destroy(new Error(`timeout: ${method} ${url}`)));
    if (data) req.write(data);
    req.end();
  });
}

// http is required above; keep the reference explicit for older Node parsers.
const http = require('http');

function which(command) {
  if (command.includes('/')) return fs.existsSync(command) ? command : null;
  const pathDirs = (process.env.PATH || '').split(path.delimiter).filter(Boolean);
  for (const dir of pathDirs) {
    const candidate = path.join(dir, command);
    try {
      if (fs.existsSync(candidate) && fs.accessSync(candidate, fs.constants.X_OK) === undefined) return candidate;
    } catch (_) { /* keep looking */ }
  }
  return null;
}

function findChrome(explicit) {
  if (explicit) {
    if (!fs.existsSync(explicit)) throw new Error(`chrome executable not found: ${explicit}`);
    return explicit;
  }
  const env = process.env.CHROME_PATH || process.env.CHROMIUM_PATH || process.env.BRAVE_PATH;
  if (env && fs.existsSync(env)) return env;
  const candidates = [
    '/opt/brave-bin/brave', '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium', '/usr/bin/chromium-browser', 'google-chrome',
    'google-chrome-stable', 'chromium', 'chromium-browser', 'brave', '/usr/bin/brave',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  ];
  for (const candidate of candidates) {
    const found = which(candidate);
    if (found) return found;
  }
  throw new Error('no Chrome/Chromium/Brave found; pass --chrome PATH or set CHROME_PATH');
}

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port;
      server.close(() => resolve(port));
    });
  });
}

async function launchChrome(chrome, profile, headless) {
  const port = await freePort();
  const child = spawn(chrome, [
    ...(headless ? ['--headless'] : []),
    '--no-sandbox',
    '--disable-gpu',
    '--disable-dev-shm-usage',
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-background-networking',
    '--disable-component-update',
    '--no-pings',
    '--remote-debugging-address=127.0.0.1',
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${profile}`,
    'about:blank',
  ], { stdio: ['ignore', 'pipe', 'pipe'] });

  let stderr = '';
  child.stderr.on('data', (chunk) => { stderr += chunk; });
  child.stdout.on('data', () => { /* keep the pipe drained */ });

  const deadline = Date.now() + 45000;
  let version = null;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`browser exited early with code ${child.exitCode}: ${stderr.slice(-2000)}`);
    }
    try {
      version = await httpJson(`http://127.0.0.1:${port}/json/version`, 'GET', null, 1000);
      break;
    } catch (_) {
      await sleep(150);
    }
  }
  if (!version) {
    child.kill('SIGKILL');
    throw new Error(`browser DevTools did not start: ${stderr.slice(-2000)}`);
  }
  return { child, port, version, stderr: () => stderr };
}

class CDP {
  constructor(webSocketUrl) {
    this.ws = new WebSocket(webSocketUrl);
    this.nextId = 1;
    this.pending = new Map();
    this.handlers = new Map();
    this.closed = false;
  }

  async open() {
    if (typeof WebSocket === 'undefined') {
      throw new Error('global WebSocket is unavailable; Node 22+ is required');
    }
    await new Promise((resolve, reject) => {
      this.ws.onopen = () => resolve();
      this.ws.onerror = (event) => reject(new Error(`websocket error: ${event.message || 'unknown'}`));
      this.ws.onclose = () => {
        if (!this.closed) {
          for (const { reject } of this.pending.values()) reject(new Error('websocket closed'));
          this.pending.clear();
        }
      };
    });
    this.ws.onmessage = (event) => {
      let message;
      try { message = JSON.parse(event.data); } catch (_) { return; }
      if (message.id && this.pending.has(message.id)) {
        const { resolve, reject } = this.pending.get(message.id);
        this.pending.delete(message.id);
        if (message.error) reject(new Error(`${message.error.message || 'CDP error'}`));
        else resolve(message.result);
        return;
      }
      if (message.method) {
        const handlers = this.handlers.get(message.method) || [];
        for (const handler of handlers) {
          try { handler(message.params || {}); } catch (_) { /* never let a handler break the session */ }
        }
      }
    };
  }

  on(method, handler) {
    if (!this.handlers.has(method)) this.handlers.set(method, []);
    this.handlers.get(method).push(handler);
  }

  send(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  close() {
    this.closed = true;
    try { this.ws.close(); } catch (_) { /* ignore */ }
  }
}

async function waitFor(predicate, timeoutMs, intervalMs = 100) {
  const deadline = Date.now() + timeoutMs;
  let lastError = null;
  while (Date.now() < deadline) {
    try {
      const value = await predicate();
      if (value) return value;
    } catch (error) {
      lastError = error;
    }
    await sleep(intervalMs);
  }
  throw lastError || new Error(`condition not met within ${timeoutMs}ms`);
}

async function evaluate(cdp, expression, awaitPromise = false) {
  const result = await cdp.send('Runtime.evaluate', {
    expression,
    returnByValue: true,
    awaitPromise,
  });
  if (result.exceptionDetails) {
    const text = result.exceptionDetails.text || 'evaluation failed';
    const detail = result.exceptionDetails.exception && result.exceptionDetails.exception.description;
    throw new Error(detail ? `${text}: ${detail}` : text);
  }
  return result.result && result.result.value;
}

async function navigate(cdp, url, timeoutMs = 15000) {
  await cdp.send('Page.navigate', { url });
  await waitFor(async () => {
    const state = await evaluate(cdp, 'document.readyState');
    return state === 'complete';
  }, Math.min(timeoutMs, 15000), 100);
  await sleep(200);
}

function withTimeout(promise, ms, label) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`${label} timed out after ${ms}ms`)), ms);
    promise.then(
      (value) => { clearTimeout(timer); resolve(value); },
      (error) => { clearTimeout(timer); reject(error); }
    );
  });
}

async function runStep(cdp, step, context) {
  const action = step.action;
  switch (action) {
    case 'goto': {
      const value = step.value || '/';
      const url = new URL(value, context.baseUrl).href;
      await navigate(cdp, url, step.timeout_ms || 15000);
      context.finalUrl = url;
      return { ok: true, detail: `navigated to ${url}` };
    }

    case 'click': {
      const selector = step.selector;
      if (!selector) throw new Error('click requires a selector');
      const result = await evaluate(cdp, `(() => {
        const el = document.querySelector(${JSON.stringify(selector)});
        if (!el) return { ok: false, reason: 'element not found' };
        const rect = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        if ((rect.width === 0 && rect.height === 0) || style.visibility === 'hidden' || style.display === 'none') {
          return { ok: false, reason: 'element is not visible' };
        }
        el.click();
        return { ok: true, tag: el.tagName, text: (el.textContent || '').trim().slice(0, 160) };
      })()`);
      if (!result || !result.ok) throw new Error((result && result.reason) || 'click failed');
      return result;
    }

    case 'click_text': {
      const text = step.value || step.text;
      if (!text) throw new Error('click_text requires text');
      const result = await evaluate(cdp, `(() => {
        const want = (${JSON.stringify(text)}).replace(/\\s+/g, ' ').trim().toLowerCase();
        const visible = (el) => {
          const rect = el.getBoundingClientRect();
          const style = getComputedStyle(el);
          return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
        };
        const norm = (value) => (value || '').replace(/\\s+/g, ' ').trim();
        const candidates = [...document.querySelectorAll('button, a, [role=button], label, summary, li')];
        let match = candidates.find((el) => visible(el) && norm(el.textContent).toLowerCase().includes(want));
        if (!match) {
          match = [...document.querySelectorAll('body *')].find((el) =>
            visible(el) && el.children.length === 0 && norm(el.textContent).toLowerCase().includes(want)
          );
        }
        if (!match) return { ok: false, reason: 'text not found: ' + text };
        const target = match.closest('button, a, [role=button]') || match;
        target.click();
        return { ok: true, tag: target.tagName, text: norm(target.textContent).slice(0, 160) };
      })()`);
      if (!result || !result.ok) throw new Error((result && result.reason) || 'click_text failed');
      return result;
    }

    case 'fill': {
      const selector = step.selector;
      if (!selector) throw new Error('fill requires a selector');
      const value = step.value === undefined ? '' : String(step.value);
      const result = await evaluate(cdp, `(() => {
        const el = document.querySelector(${JSON.stringify(selector)});
        if (!el) return { ok: false, reason: 'element not found' };
        if (!['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName)) return { ok: false, reason: 'not an input: ' + el.tagName };
        const proto = el instanceof HTMLTextAreaElement
          ? HTMLTextAreaElement.prototype
          : el instanceof HTMLSelectElement
            ? HTMLSelectElement.prototype
            : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        el.focus();
        setter.call(el, ${JSON.stringify(value)});
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        el.blur();
        return { ok: true, value: el.value };
      })()`);
      if (!result || !result.ok) throw new Error((result && result.reason) || 'fill failed');
      return result;
    }

    case 'wait':
    case 'assert_visible': {
      const selector = step.selector;
      if (!selector) throw new Error(`${action} requires a selector`);
      const timeout = step.timeout_ms || 10000;
      await waitFor(() => evaluate(cdp, `(() => {
        const el = document.querySelector(${JSON.stringify(selector)});
        if (!el) return false;
        const rect = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
      })()`), timeout);
      return { ok: true, detail: `visible: ${selector}` };
    }

    case 'wait_for_text':
    case 'assert_text': {
      const text = step.text || step.value;
      if (!text) throw new Error(`${action} requires text`);
      const selector = step.selector || null;
      const timeout = step.timeout_ms || 10000;
      await waitFor(() => evaluate(cdp, `(() => {
        const scope = ${selector ? `document.querySelector(${JSON.stringify(selector)})` : 'document.body'};
        if (!scope) return false;
        const norm = (value) => (value || '').replace(/\\s+/g, ' ').trim();
        return norm(scope.innerText).toLowerCase().includes(${JSON.stringify(text)}.replace(/\\s+/g, ' ').trim().toLowerCase());
      })()`), timeout);
      return { ok: true, detail: `text found: ${text}` };
    }

    case 'screenshot': {
      const name = step.value || `screenshot-${Date.now()}.png`;
      const file = path.join(context.shotsDir, name);
      fs.mkdirSync(path.dirname(file), { recursive: true });
      const result = await withTimeout(
        cdp.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false }),
        step.timeout_ms || 15000,
        'screenshot'
      );
      if (!result || !result.data) throw new Error('screenshot returned no data');
      fs.writeFileSync(file, Buffer.from(result.data, 'base64'));
      return { ok: true, detail: file, screenshot: file };
    }

    case 'eval': {
      const value = await evaluate(cdp, step.value, !!step.awaitPromise);
      const rendered = typeof value === 'string' ? value : JSON.stringify(value);
      return { ok: true, detail: String(rendered || '').slice(0, 500) };
    }

    case 'press': {
      const selector = step.selector;
      if (!selector) throw new Error('press requires a selector');
      await evaluate(cdp, `document.querySelector(${JSON.stringify(selector)})?.focus()`);
      await cdp.send('Input.dispatchKeyEvent', {
        type: 'keyDown',
        key: step.key,
        code: step.code || '',
        windowsVirtualKeyCode: step.keyCode || 0,
      });
      await cdp.send('Input.dispatchKeyEvent', {
        type: 'keyUp',
        key: step.key,
        code: step.code || '',
        windowsVirtualKeyCode: step.keyCode || 0,
      });
      return { ok: true, detail: `pressed ${step.key}` };
    }

    default:
      throw new Error(`unknown flow action: ${action}`);
  }
}

function buildReport(overrides) {
  return {
    ok: false,
    engine: 'cdp',
    browser: overrides.browser || '',
    start_url: overrides.startUrl || '',
    final_url: '',
    final_title: '',
    started: overrides.started || new Date().toISOString(),
    finished: '',
    duration_s: 0,
    steps: [],
    page_errors: [],
    console_errors: [],
    failed_requests: [],
    screenshots: [],
    failure: null,
  };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.flow) throw new Error('--flow is required');
  if (!args.url) throw new Error('--url is required');
  const flow = JSON.parse(fs.readFileSync(args.flow, 'utf8'));
  const outPath = args.out || 'cdp-report.json';
  const shotsDir = args.shots || path.dirname(outPath);
  fs.mkdirSync(path.dirname(outPath), { recursive: true });
  fs.mkdirSync(shotsDir, { recursive: true });

  const startedAt = new Date();
  const report = buildReport({
    browser: args.chrome ? path.basename(args.chrome) : '',
    startUrl: args.url,
    started: startedAt.toISOString(),
  });
  report.timeout_ms = Number(args['timeout-ms'] || flow.timeout_ms || 145000);
  report.fail_on_page_error = flow.fail_on_page_error !== false;
  report.fail_on_console_error = flow.fail_on_console_error === true;
  report.fail_on_failed_request = flow.fail_on_failed_request === true;

  let browser = null;
  let cdp = null;
  let currentStep = null;
  let cleanupDone = false;

  const cleanup = async () => {
    if (cleanupDone) return;
    cleanupDone = true;
    if (cdp) { try { cdp.close(); } catch (_) { /* ignore */ } }
    if (browser && browser.child.exitCode === null) {
      try { browser.child.kill('SIGKILL'); } catch (_) { /* ignore */ }
      await sleep(300);
    }
    if (!args['keep-profile'] && browser && browser.profile) {
      try {
        fs.rmSync(browser.profile, { recursive: true, force: true, maxRetries: 20, retryDelay: 50 });
      } catch (error) {
        console.error(`profile cleanup: ${error.message}`);
      }
    }
  };

  try {
    const chrome = findChrome(args.chrome);
    const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'sandbox-cdp-'));
    const launched = await launchChrome(chrome, profile, true);
    browser = { child: launched.child, port: launched.port, profile, version: launched.version, stderr: launched.stderr };
    report.browser = path.basename(chrome);
    const targets = await httpJson(`http://127.0.0.1:${browser.port}/json/list`, 'GET', null, 3000);
    const page = targets.find((target) => target.type === 'page');
    if (!page) throw new Error('browser has no page target');
    cdp = new CDP(page.webSocketDebuggerUrl);
    await cdp.open();
    cdp.on('Runtime.exceptionThrown', (params) => {
      const detail = params.exceptionDetails;
      const message = (detail && (detail.exception && detail.exception.description)) || (detail && detail.text) || 'page error';
      report.page_errors.push(String(message));
    });
    cdp.on('Runtime.consoleAPICalled', (params) => {
      if (params.type === 'error') {
        const text = (params.args || []).map((arg) => arg.value !== undefined ? arg.value : (arg.description || '')).join(' ');
        report.console_errors.push(text);
      }
    });
    cdp.on('Network.requestFailed', (params) => {
      report.failed_requests.push({ url: params.request && params.request.url, error_text: params.errorText });
    });
    cdp.on('Network.loadingFailed', (params) => {
      report.failed_requests.push({ url: params.request && params.request.url, error_text: params.errorText });
    });
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Log.enable');
    await cdp.send('Network.enable');

    const baseUrl = args.url.replace(/\/$/, '');
    const start = flow.start || '/';
    const startUrl = new URL(start, baseUrl + '/').href;
    report.start_url = startUrl;
    await navigate(cdp, startUrl, 15000);

    const deadline = Date.now() + report.timeout_ms;
    for (let index = 0; index < flow.steps.length; index++) {
      if (Date.now() > deadline) throw new Error(`flow timed out after ${report.timeout_ms}ms`);
      const step = flow.steps[index];
      currentStep = { index, action: step.action, started: new Date().toISOString() };
      const stepStarted = Date.now();
      const result = await withTimeout(
        runStep(cdp, step, { baseUrl, shotsDir, finalUrl: startUrl }),
        step.timeout_ms || report.timeout_ms - (Date.now() - startedAt.getTime()),
        `step ${index} (${step.action})`
      );
      currentStep.finished = new Date().toISOString();
      currentStep.duration_ms = Date.now() - stepStarted;
      currentStep.ok = true;
      currentStep.detail = result.detail || '';
      if (result.screenshot) report.screenshots.push(result.screenshot);
      report.steps.push(currentStep);
    }

    const title = await evaluate(cdp, 'document.title').catch(() => '');
    report.final_url = await evaluate(cdp, 'location.href').catch(() => '');
    report.final_title = title || '';

    if (report.fail_on_page_error && report.page_errors.length) {
      throw new Error(`page errors: ${report.page_errors[0]}`);
    }
    if (report.fail_on_console_error && report.console_errors.length) {
      throw new Error(`console errors: ${report.console_errors[0]}`);
    }
    if (report.fail_on_failed_request && report.failed_requests.length) {
      throw new Error(`failed requests: ${report.failed_requests[0].url}`);
    }

    report.ok = true;
    process.exitCode = 0;
  } catch (error) {
    report.ok = false;
    report.failure = {
      step: currentStep ? currentStep.index : null,
      action: currentStep ? currentStep.action : null,
      message: error && error.message ? error.message : String(error),
    };
    if (cdp) {
      try {
        const shot = path.join(shotsDir, 'failure.png');
        fs.mkdirSync(shotsDir, { recursive: true });
        const result = await cdp.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
        if (result && result.data) fs.writeFileSync(shot, Buffer.from(result.data, 'base64'));
        report.screenshots.push(shot);
      } catch (_) { /* the page may already be gone */ }
    }
    process.exitCode = 1;
  } finally {
    report.duration_s = Math.round((Date.now() - startedAt.getTime()) / 1000);
    report.finished = new Date().toISOString();
    fs.writeFileSync(outPath, JSON.stringify(report, null, 2) + '\n');
    const summary = report.ok
      ? `PASS cdp flow in ${report.duration_s}s`
      : `FAIL cdp flow in ${report.duration_s}s: ${report.failure ? report.failure.message : 'unknown error'}`;
    console.log(summary);
    if (!report.ok && report.failure) {
      console.log(`  step ${report.failure.step} (${report.failure.action}): ${report.failure.message}`);
    }
    await cleanup();
  }
}

main().catch((error) => {
  console.error(`cdp_flow crashed: ${error && error.stack ? error.stack : error}`);
  process.exit(2);
});