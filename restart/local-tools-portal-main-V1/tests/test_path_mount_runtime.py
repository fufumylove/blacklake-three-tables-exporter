from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class PathMountRuntimeTests(unittest.TestCase):
    def test_url_navigation_and_request_body_boundaries(self):
        script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const listeners = {};
const context = {URL, Request, HTMLFormElement: class {}, window: {location: {
 origin: 'https://company.example', href: 'https://company.example/tools/changxiang?page=2',
 pathname: '/tools/changxiang'}}, document: {
 querySelector: selector => ({content: selector.includes("portal-path-prefix") ? "/tools" : '["/tools/purchase_inbound"]'}),
 addEventListener: (type, fn) => {listeners[type] = fn;}
}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
const api = context.PortalMount;
assert.equal(api.pathname, '/changxiang');
assert.equal(api.url('/tools/purchase_inbound'), 'https://company.example/tools/tools/purchase_inbound');
assert.equal(api.url('/tools/tools/purchase_inbound'), 'https://company.example/tools/tools/purchase_inbound');
assert.equal(new api.URL('/tools/purchase_inbound', context.window.location.origin).pathname, '/tools/purchase_inbound');
assert.equal(new api.URL('/tools/tools/purchase_inbound', context.window.location.origin).pathname, '/tools/purchase_inbound');
for (const path of ['/login', '/api/echo?a=1&b=2', '/static/app.js', '/download/a']) {
 assert.equal(api.url(path), 'https://company.example/tools' + path);
 assert.equal(api.url(api.url(path)), api.url(path));
}
assert.equal(new api.URL('/tools/changxiang?page=2', context.window.location.origin).pathname, '/changxiang');
assert.equal(api.url('https://outside.example/a'), 'https://outside.example/a');
assert.equal(api.url('blob:https://company.example/blob'), 'blob:https://company.example/blob');
assert.equal(api.url('#section'), '#section');
let href = '/download/a?name=one';
listeners.click({target: {closest: () => ({getAttribute: () => href, setAttribute: (key,value) => href=value})}});
assert.equal(href, 'https://company.example/tools/download/a?name=one');
// Simulate native named-control shadowing, including the admin action field.
for (const action of ['/admin/users', '/tools/admin/users', '', null]) {
 const form = new context.HTMLFormElement();
 const control = {value: 'create_user', toString: () => '[object HTMLInputElement]'};
 let attribute = action;
 Object.defineProperty(form, 'action', {get: () => control, set: () => assert.fail('shadowed property written')});
 form.getAttribute = key => {assert.equal(key, 'action'); return attribute;};
 form.setAttribute = (key, value) => {assert.equal(key, 'action'); attribute = value;};
 listeners.submit({target: form});
 assert.equal(attribute, action ? 'https://company.example/tools/admin/users' : context.window.location.href);
 assert.equal(form.action.value, 'create_user');
}
listeners.submit({target: {}});
const original = new Request('https://company.example/api/echo', {method:'POST', headers:{'X-Test':'kept'}, body:'raw=/unchanged'});
const mapped = api.request(original);
assert.equal(mapped.method, 'POST'); assert.equal(mapped.headers.get('X-Test'), 'kept');
assert.equal(mapped.url, 'https://company.example/tools/api/echo');
mapped.text().then(body => assert.equal(body, 'raw=/unchanged'));
'''
        result = subprocess.run(['node', '-e', script, str(ROOT / 'static/path_mount.js')],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
