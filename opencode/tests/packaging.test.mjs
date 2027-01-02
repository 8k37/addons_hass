import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const read = (file) => readFileSync(new URL(`../${file}`, import.meta.url), 'utf8');

test('bridge is shipped as an opt-in plugin with locked production dependencies', () => {
  const docker = read('Dockerfile');
  assert.match(docker, /COPY plugins\/vk-bridge \/opt\/opencode\/plugins\/vk-bridge/);
  assert.match(docker, /npm ci --omit=dev/);
  assert.equal(read('plugins/vk-bridge/package-lock.json').includes('"lockfileVersion"'), true);
});

test('addon bridge is disabled by default and exports only explicitly configured settings', () => {
  const config = read('config.yaml');
  const run = read('rootfs/etc/s6-overlay/s6-rc.d/opencode/run');
  assert.match(config, /vk_bridge_enabled: false/);
  assert.match(config, /vk_bridge_url: ""/);
  assert.match(config, /vk_bridge_api_token: password\?/);
  assert.match(config, /vk_bridge_allow_private_http: false/);
  assert.match(run, /VK_BRIDGE_ENABLED/);
  assert.match(run, /VK_BRIDGE_URL/);
  assert.match(run, /VK_BRIDGE_API_TOKEN/);
  assert.match(run, /VK_BRIDGE_DIRECTORY/);
  assert.match(run, /VK_BRIDGE_ALLOW_PRIVATE_HTTP/);
  assert.doesNotMatch(run, /(?:echo|log\.(?:info|warning|error)).*\$\{?VK_BRIDGE_API_TOKEN/);
  assert.doesNotMatch(run, /cp .*\.opencode\/plugins/);
});

test('both addon locales explain the bridge and its external-data boundary', () => {
  for (const language of ['en', 'ru']) {
    const text = read(`translations/${language}.yaml`);
    for (const key of ['vk_bridge_enabled', 'vk_bridge_url', 'vk_bridge_api_token', 'vk_bridge_allow_private_http']) {
      assert.match(text, new RegExp(`  ${key}:`));
    }
    assert.match(text, /VK|ВК/);
  }
});
