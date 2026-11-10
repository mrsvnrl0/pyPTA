"""Browser-level regressions for durable neural warning dismissal.

The dashboard's ``bindWarnings`` is exercised under Node's VM with a tiny
mocked DOM and localStorage. This is deliberately minimal: it loads the real
production ``dashboard.js`` and extracts only the warning binder, so it tests
the shipped behaviour rather than a reimplementation of it.
"""

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent
DASHBOARD_JS = REPO / "adaptive_crypto" / "static" / "dashboard.js"


HARNESS = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');

const source = fs.readFileSync(process.argv[2], 'utf8');
const start = source.indexOf('const boundNotices = new WeakSet();');
const call = source.indexOf('bindWarnings();', start);
if (start === -1 || call === -1) throw new Error('bindWarnings markers not found');
const snippet = source.slice(start, call);

function makeStore() { return {}; }
function makeLocalStorage(store) {
  return {
    getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v) { store[k] = String(v); },
  };
}
function makeDocument() {
  return {
    notices: [],
    querySelectorAll(sel) { return sel === '[data-warning-id]' ? this.notices : []; },
    addEventListener() {},
  };
}
function makeNotice(id) {
  const notice = { dataset: { warningId: id }, removed: false, remove() { this.removed = true; } };
  const button = { hidden: true, _handler: null };
  button.addEventListener = (ev, fn) => { if (ev === 'click') button._handler = fn; };
  button.click = () => { if (button._handler) button._handler(); };
  notice.querySelector = sel => (sel === '.notice-dismiss' ? button : null);
  notice._button = button;
  return notice;
}
function env(store) {
  const document = makeDocument();
  const localStorage = makeLocalStorage(store);
  const ctx = { document, localStorage };
  vm.createContext(ctx);
  const bindWarnings = vm.runInContext(snippet + '\n;bindWarnings;', ctx);
  return { document, localStorage, store, bindWarnings };
}

const SETTINGS_TEXT = 'Settings changed; recorded neural entries, stops, costs and consumed candles remain fixed.';
const ENGINE = 'smc-parente-v1';
const SETTINGS_ID = ENGINE + ':' + SETTINGS_TEXT;

const results = [];
function scenario(name, fn) {
  try { fn(); results.push({ name, ok: true }); }
  catch (e) { results.push({ name, ok: false, error: String(e && e.message || e) }); }
}

scenario('dismiss-no-notice-navigation-return', () => {
  const store = makeStore();
  const p1 = env(store);
  const n1 = makeNotice(SETTINGS_ID); p1.document.notices = [n1];
  p1.bindWarnings();
  if (n1.removed) throw new Error('notice should be visible before dismissal');
  n1._button.click();
  if (!n1.removed) throw new Error('notice not removed after dismissal');
  if (!JSON.parse(store['adaptive-crypto-dismissed-warnings']).includes(SETTINGS_ID))
    throw new Error('dismissal not persisted');

  const p2 = env(store); p2.document.notices = [];
  p2.bindWarnings();
  if (!JSON.parse(store['adaptive-crypto-dismissed-warnings']).includes(SETTINGS_ID))
    throw new Error('dismissal pruned after navigation to a page with no notices');

  const p3 = env(store);
  const n3 = makeNotice(SETTINGS_ID); p3.document.notices = [n3];
  p3.bindWarnings();
  if (!n3.removed) throw new Error('dismissal not effective after returning');
});

scenario('repeated-refresh-keeps-dismissed', () => {
  const store = makeStore();
  const id = ENGINE + ':refresh-warning';
  const p = env(store);
  const n1 = makeNotice(id); p.document.notices = [n1];
  p.bindWarnings();
  n1._button.click();
  const n2 = makeNotice(id); p.document.notices = [n2];
  p.bindWarnings();
  if (!n2.removed) throw new Error('warning reappeared after live refresh');
});

scenario('new-distinct-warning-stays-visible', () => {
  const store = makeStore();
  const p = env(store);
  const a = makeNotice(ENGINE + ':alpha');
  const b = makeNotice(ENGINE + ':beta');
  p.document.notices = [a, b];
  p.bindWarnings();
  a._button.click();
  if (!a.removed) throw new Error('dismissed warning not removed');
  if (b.removed) throw new Error('distinct warning wrongly removed');
});

scenario('legacy-index-migration', () => {
  const store = makeStore();
  store['adaptive-crypto-dismissed-warnings'] = JSON.stringify([ENGINE + ':7:' + SETTINGS_TEXT]);
  const p = env(store);
  const n = makeNotice(SETTINGS_ID); p.document.notices = [n];
  p.bindWarnings();
  if (!n.removed) throw new Error('legacy index dismissal not matched');
});

scenario('legacy-colon-and-distinct-suffix', () => {
  const store = makeStore();
  store['adaptive-crypto-dismissed-warnings'] = JSON.stringify([ENGINE + ':3:foo:bar']);
  const p = env(store);
  const n = makeNotice(ENGINE + ':foo:bar'); p.document.notices = [n];
  p.bindWarnings();
  if (!n.removed) throw new Error('colon-containing warning not dismissed');

  const store2 = makeStore();
  store2['adaptive-crypto-dismissed-warnings'] = JSON.stringify([ENGINE + ':0:foo:bar']);
  const p2 = env(store2);
  const d = makeNotice(ENGINE + ':bar'); p2.document.notices = [d];
  p2.bindWarnings();
  if (d.removed) throw new Error('distinct suffix-ending warning wrongly dismissed');
});

scenario('malformed-and-unavailable-storage', () => {
  const store = makeStore();
  store['adaptive-crypto-dismissed-warnings'] = 'not-json{{{';
  const p = env(store);
  const n = makeNotice(ENGINE + ':x'); p.document.notices = [n];
  p.bindWarnings();
  n._button.click();
  if (!n.removed) throw new Error('dismissal failed with malformed storage');

  const store2 = makeStore();
  const p2 = env(store2);
  p2.localStorage.getItem = () => { throw new Error('blocked'); };
  p2.localStorage.setItem = () => { throw new Error('blocked'); };
  const m = makeNotice(ENGINE + ':y'); p2.document.notices = [m];
  p2.bindWarnings();
  m._button.click();
  if (!m.removed) throw new Error('dismissal failed when storage blocked');
  const m2 = makeNotice(ENGINE + ':y'); p2.document.notices = [m2];
  p2.bindWarnings();
  if (!m2.removed) throw new Error('in-memory fallback lost after storage-blocked dismissal');
});

scenario('cross-tab-dismissal-not-overwritten', () => {
  const store = makeStore();
  const idX = ENGINE + ':tab-x';
  const idY = ENGINE + ':tab-y';
  const tabA = env(store);
  const a = makeNotice(idY); tabA.document.notices = [a];
  tabA.bindWarnings();
  const tabB = env(store);
  const b = makeNotice(idX); tabB.document.notices = [b];
  tabB.bindWarnings();
  b._button.click();
  if (!JSON.parse(store['adaptive-crypto-dismissed-warnings']).includes(idX))
    throw new Error('tab B dismissal not persisted');
  a._button.click();
  const merged = JSON.parse(store['adaptive-crypto-dismissed-warnings']);
  if (!merged.includes(idX)) throw new Error('tab B dismissal overwritten by tab A');
  if (!merged.includes(idY)) throw new Error('tab A dismissal missing after merge');
});

console.log(JSON.stringify(results));
"""


def run_harness(js_path):
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as handle:
        handle.write(HARNESS)
        harness = handle.name
    try:
        proc = subprocess.run(
            ["node", harness, str(js_path)],
            capture_output=True, text=True, cwd=str(REPO),
        )
    finally:
        Path(harness).unlink(missing_ok=True)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stdout}\n{proc.stderr}")
    return json.loads(proc.stdout)


class WarningDismissalTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for browser-level JS regressions")
    def test_all_browser_scenarios_pass(self):
        results = run_harness(DASHBOARD_JS)
        by_name = {item["name"]: item for item in results}
        self.assertEqual(
            set(by_name),
            {
                "dismiss-no-notice-navigation-return",
                "repeated-refresh-keeps-dismissed",
                "new-distinct-warning-stays-visible",
                "legacy-index-migration",
                "legacy-colon-and-distinct-suffix",
                "malformed-and-unavailable-storage",
                "cross-tab-dismissal-not-overwritten",
            },
        )
        for name, item in by_name.items():
            self.assertTrue(item["ok"], f"{name}: {item.get('error')}")

    def test_template_warning_ids_stable_under_reorder(self):
        import jinja2

        template = (REPO / "adaptive_crypto" / "templates" / "neural_dashboard.html").read_text(encoding="utf-8")
        loop_line = next(line for line in template.splitlines() if "data-warning-id" in line)

        def render_ids(warnings, engine="smc-parente-v1"):
            class Namespace:
                pass

            context = Namespace()
            context.engine = engine
            context.state = Namespace()
            context.state.warnings = warnings
            html = jinja2.Template(loop_line).render(s=context)
            return re.findall(r'data-warning-id="([^"]*)"', html)

        first = "Settings changed; recorded neural entries, stops, costs and consumed candles remain fixed."
        second = "A second distinct retained notice"
        self.assertEqual(render_ids([first, second]), ["smc-parente-v1:" + first, "smc-parente-v1:" + second])

        third = "A third distinct retained notice"
        self.assertEqual(
            render_ids([second, first, third]),
            ["smc-parente-v1:" + second, "smc-parente-v1:" + first, "smc-parente-v1:" + third],
        )


if __name__ == "__main__":
    unittest.main()
