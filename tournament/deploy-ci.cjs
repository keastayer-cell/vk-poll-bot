'use strict';

// Never forward arbitrary VK responses, signed upload URLs or secrets to Actions.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const { setTimeout: sleep } = require('node:timers/promises');
const config = require('./vk-hosting-config.json');
const log = msg => fs.writeSync(1, msg + '\n');
function fail(msg) {
  log('::error::' + msg);
  process.exit(1);
}
const html = fs.readFileSync('build/index.html');
function check() {
  assert.deepEqual(config, {
    app_id: 54969294, static_path: 'build',
    endpoints: { mobile: 'index.html', web: 'index.html', mvk: 'index.html' },
    noprompt: true, update_prod: true, update_dev: false
  });
  assert.deepEqual(fs.readdirSync('build'), ['index.html']);
  assert(fs.lstatSync('build/index.html').isFile());
  const page = html.toString();
  assert(page.includes("window.vkBridge.send('VKWebAppInit')"));
  assert(!/local-preview\.js|localPreview|startTrial|ownerDigest|MINI_APPS_ACCESS_TOKEN|vk1\.a\.|players:\s*\[\s*["']/.test(page));
  assert(page.includes('const demo = cup === "demo";'));
  assert(page.includes('Демо · Сброс при обновлении'));
  const scripts = [...page.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  assert.equal(scripts.length, 2);
  for (const [, js] of scripts) new vm.Script(js);
  log('Verified standalone production HTML and VK application 54969294.');
}

async function publish() {
  const token = process.env.MINI_APPS_ACCESS_TOKEN;
  if (!token || /\s/.test(token)) fail('Missing or invalid GitHub Actions secret MINI_APPS_ACCESS_TOKEN.');
  if (process.env.MINI_APPS_ENVIRONMENT !== 'production' || process.env.MINI_APPS_APP_ID)
    fail('Unexpected deployment target.');
  if (html.includes(token)) fail('Credential detected in build.');
  let production = false;
  const urls = new Set();
  for (const level of ['info', 'log', 'warn', 'error', 'debug']) {
    console[level] = (...args) => {
      const msg = String(args[0] ?? '').replace(/\x1b\[[0-9;]*m/g, '');
      if (/confirm deploy on your phone|enter code from Administration/i.test(msg))
        fail('VK requested manual confirmation. Production update not verified.');
      if (/Try to retrieve access token|open this url in browser/i.test(msg))
        fail('Interactive authorization is disabled in CI.');
      if (/Uploaded version \d+/.test(msg)) log('VK accepted the uploaded version.');
      if (msg.includes('URLs changed for production:')) production = true;
      if (msg.includes('URLs changed for dev:')) production = false;
      const url = msg.match(/https:\/\/prod-app54969294-[a-z0-9]+\.pages(?:-ac)?\.vk-apps\.(?:ru|com)\/index\.html$/);
      if (production && url) urls.add(url[0]);
      if (level === 'error') {
        // The CLI wraps VK API failures as "Error: <number>: <message>".
        const code = msg.match(/(?:error code: #|^(?:Error: )?)(\d{1,5})(?=:|\s|$)/i);
        const category = [
          [/limit|too many|too frequent/i, 'rate limit'],
          [/authoriz|token invalid/i, 'authorization'],
          [/permission|access denied/i, 'permissions'],
          [/upload_url is undefined/i, 'upload server unavailable'],
          [/missing task version/i, 'missing upload version'],
          [/fetch failed|network|timed out|ECONN/i, 'network'],
          [/invalid.*zip|archive/i, 'archive'],
        ].find(([pattern]) => pattern.test(msg));
        log('VK deployment error' + (code ? ' #' + code[1] : '') +
          (category ? ' (' + category[1] + ')' : '') + '. Raw response withheld.');
      }
    };
  }
  const deploy = require('@vkontakte/vk-miniapps-deploy');
  if (!await deploy.run(config)) fail('VK Hosting deployment failed.');
  delete process.env.MINI_APPS_ACCESS_TOKEN;
  if (!urls.size) fail('VK did not report a production URL for 54969294.');
  for (const url of urls) {
    for (let i = 0; i < 5; i++) {
      try {
        const response = await fetch(url, {redirect:'error', signal:AbortSignal.timeout(12000)});
        if (response.ok && html.equals(Buffer.from(await response.arrayBuffer()))) {
          log('Verified production without manual confirmation: ' + url);
          break;
        }
      } catch { /* Retry temporary CDN failures without logging response data. */ }
      if (i === 4) fail('Could not verify the published HTML against the build.');
      await sleep(3000);
    }
  }
}
check();
if (process.argv[2] !== '--check') {
  publish().then(() => process.exit(0)).catch(() => fail('VK publication failed. Raw response withheld.'));
}
