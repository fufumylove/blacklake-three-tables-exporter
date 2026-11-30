"""Run the shipped chat client against synthetic DOM and stream boundaries."""

from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "static/assistant_chat.js"


class AssistantChatFrontendRuntimeTests(unittest.TestCase):
    def run_js(self, assertions):
        setup = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.attrs = {}; this.classes = [];
    this.textContent = ''; this.disabled = false;
    this.classList = {add: name => this.classes.push(name)};
  }
  append(...children) { this.children.push(...children); }
  replaceChildren() { this.children = []; this.textContent = ''; }
  setAttribute(key, value) { this.attrs[key] = value; }
  removeAttribute(key) { delete this.attrs[key]; }
  addEventListener(name, listener) { this[name] = listener; }
  querySelector() { return null; }
  focus() { this.focused = true; }
  after(element) { this.afterElement = element; }
}
const frame = event => 'data: ' + JSON.stringify(event) + '\n\n';
const delta = {event: 'delta', text: '正在生成的片段'};
const done = {event: 'done', answer: '完整且已保存的回答', model: 'deepseek-flash'};
async function submit(chunks, {tailError = false, cancelError = false} = {}) {
  const input = new Element('textarea'); input.value = '用户原问题';
  const form = new Element('form'); form.action = '/chat'; form.querySelector = () => input;
  const transcript = new Element('transcript');
  const controls = [new Element('submit'), new Element('reset')];
  let reads = 0, cancellations = 0, copied = '';
  const document = {
    createElement: tag => new Element(tag),
    createTextNode: text => ({textContent: text}),
    querySelector: () => transcript,
    querySelectorAll: selector => selector === '[data-chat-form]' ? [form]
      : selector === '[data-chat-answer]' ? [] : controls,
  };
  const reader = {
    async read() {
      const index = reads++;
      if (index < chunks.length) return {done: false, value: new TextEncoder().encode(chunks[index])};
      if (tailError) throw new Error('连接尾部断开');
      return {done: true};
    },
    async cancel() {
      cancellations++;
      if (cancelError) throw new Error('关闭连接失败');
    },
  };
  const fetch = async () => ({ok: true, headers: {get: () => 'text/event-stream'},
    body: {getReader: () => reader}});
  vm.runInNewContext(source, {document, window: {fetch, ReadableStream: true}, fetch,
    TextDecoder, FormData: class {}, URL, location: {origin: 'https://test.invalid'},
    navigator: {clipboard: {writeText: async text => {copied = text;}}}});
  await form.submit({preventDefault() {}});
  const output = transcript.children[0];
  const status = output.children[1];
  const answer = output.children[2];
  const copies = output.children.filter(element => element.tag === 'button');
  if (copies.length) await copies[0].click();
  assert.equal(input.readOnly, false);
  assert.equal(input.focused, true);
  assert.equal(form.attrs['aria-busy'], undefined);
  assert.ok(controls.every(control => !control.disabled));
  assert.equal(cancellations, 1);
  return {input, output, status, answer, copies, reads, copied};
}
function assertComplete(result) {
  assert.equal(result.status.textContent, '回答完成');
  assert.equal(result.output.attrs['data-incomplete'], undefined);
  assert.ok(!result.status.classes.includes('is-error'));
  assert.equal(result.input.value, '');
  assert.equal(result.copies.length, 1);
  assert.equal(result.copied, done.answer);
  assert.equal(result.answer.children[0].children[0].textContent, done.answer);
}
function assertIncomplete(result) {
  assert.equal(result.output.attrs['data-incomplete'], 'true');
  assert.ok(result.status.classes.includes('is-error'));
  assert.equal(result.input.value, '用户原问题');
  assert.equal(result.copies.length, 0);
  assert.equal(result.answer.textContent, delta.text);
}
"""
        node = shutil.which("node")
        self.assertIsNotNone(node, "The frontend regression requires the configured Node runtime.")
        result = subprocess.run(
            [node, "-e", setup + "\n(async () => {\n" + assertions
             + "\n})().catch(error => { console.error(error); process.exitCode = 1; });", str(SCRIPT)],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_saved_answer_is_terminal_before_a_tail_read_rejection(self):
        self.run_js(r"""
const result = await submit([frame(delta) + frame(done)], {tailError: true});
assertComplete(result);
assert.equal(result.reads, 1, 'Do not read again after the saved-answer confirmation.');
""")

    def test_saved_answer_ignores_later_error_and_duplicate_done_frames(self):
        self.run_js(r"""
const tail = frame({event: 'error', message: '过期的尾部错误'})
  + frame({...done, answer: '不应覆盖的第二个结果'});
const result = await submit([frame(delta) + frame(done) + tail]);
assertComplete(result);
assert.equal(result.reads, 1);
""")

    def test_saved_answer_survives_reader_cleanup_failure(self):
        self.run_js(r"""
const result = await submit([frame(done)], {cancelError: true});
assertComplete(result);
assert.equal(result.reads, 1);
""")

    def test_eof_without_done_keeps_partial_answer_and_question_marked_incomplete(self):
        self.run_js(r"""
const result = await submit([frame(delta)]);
assertIncomplete(result);
assert.match(result.status.textContent, /尚未确认完成/);
""")

    def test_precompletion_error_or_network_disconnect_keeps_question_for_retry(self):
        self.run_js(r"""
const failure = await submit([frame(delta) + frame({event: 'error', message: '回答未完成，请重试'})]);
assertIncomplete(failure);
assert.equal(failure.status.textContent, '回答未完成，请重试');
const disconnect = await submit([frame(delta)], {tailError: true});
assertIncomplete(disconnect);
assert.equal(disconnect.status.textContent, '连接尾部断开');
""")

    def test_done_split_between_reads_confirms_only_the_final_saved_answer(self):
        self.run_js(r"""
const completeFrame = frame(done);
const split = Math.floor(completeFrame.length / 2);
const result = await submit([frame(delta) + completeFrame.slice(0, split),
  completeFrame.slice(split)], {tailError: true});
assertComplete(result);
assert.equal(result.reads, 2);
""")


if __name__ == "__main__":
    unittest.main()
