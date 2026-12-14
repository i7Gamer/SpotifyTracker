// Exercise the actual dashboard handlers. The Flask tests cover the hrefs,
// server-side filtering and disabled placeholders. No browser dependency.
const assert = require('node:assert/strict');

const gridEvents = {}, windowEvents = {};
let focused, scrolledTo, openHistory;
const days = Array.from({ length: 10 }, (_, i) => {
  const date = '2026-03-' + (22 + i);
  return {
    dataset: {date, count: '1', time: '2m'},
    href: '/history?interval=custom&startDate=' + date + '&endDate=' + date,
    tabIndex: i === 9 ? 0 : -1,
    matches() { return true; },
    closest() { return this; },
    focus() { focused = this; gridEvents.focusin({ target: this }); },
    scrollIntoView() { scrolledTo = this; },
  };
});
const grid = {
  parentElement: { scrollWidth: 400 },
  querySelectorAll() { return days; },
  querySelector() { return days[9]; },
  addEventListener(name, fn) { gridEvents[name] = fn; },
};
const elements = {
  calendarSelection: {},
  calendarHistory: {
    hidden: true,
    addEventListener(name, fn) { if (name === 'click') openHistory = fn; },
  },
};
global.document = {
  body: { addEventListener() {} },
  addEventListener() {},
  querySelector(selector) { return selector === '.streak-calendar-grid' ? grid : null; },
  getElementById(id) { return elements[id] || null; },
};
global.window = {
  addEventListener(name, fn) { windowEvents[name] = fn; },
  matchMedia() { return { matches: true }; },
};
global.location = { hash: '' };
const priorState = { htmx: true };
global.history = {
  state: priorState,
  replaceState(state, title, hash) {
    assert.equal(state, priorState);
    assert.match(hash, /^#listening-\d{4}-\d{2}-\d{2}$/);
    location.hash = hash;
  },
};
require('../static/js/dashboard-page.js');

function selected(day) {
  assert.deepEqual(days.filter(cell => cell.tabIndex === 0), [day]);
  assert.equal(elements.calendarHistory.href, day.href);
  assert.equal(elements.calendarHistory.hidden, false);
  assert.match(elements.calendarSelection.textContent, /1 play · 2m$/);
}
function fire(type, target, extra) {
  let prevented = false;
  gridEvents[type]({ target, preventDefault() { prevented = true; }, ...extra });
  return prevented;
}

selected(days[9]);
assert.equal(grid.parentElement.scrollLeft, 400);
assert.equal(focused, undefined);
assert.equal(fire('keydown', days[9], { key: 'ArrowLeft' }), true);
assert.equal(focused, days[2]);
selected(days[2]);
assert.equal(fire('keydown', focused, { key: 'ArrowUp' }), true);
selected(days[1]);
assert.equal(fire('keydown', focused, { key: 'ArrowLeft', altKey: true }), false);
assert.equal(fire('keydown', focused, { key: 'Enter' }), false);
assert.equal(location.hash, ''); // moving focus doesn't write history

// Touch previews the link (including legacy coarse-pointer clicks); a mouse,
// keyboard or screen-reader activation can follow the day link directly.
assert.equal(fire('click', days[7], { pointerType: 'touch', detail: 1 }), true);
selected(days[7]);
assert.equal(location.hash, '#listening-2026-03-29');
assert.equal(fire('click', days[5], { detail: 1 }), true);
assert.equal(fire('click', days[4], { detail: 0 }), false);
assert.equal(fire('click', days[3], { pointerType: 'mouse', detail: 1 }), false);
assert.equal(fire('click', days[1], { ctrlKey: true }), false);
assert.equal(location.hash, '#listening-2026-03-25');
days[8].focus();
openHistory();
assert.equal(location.hash, '#listening-2026-03-30');

// On Back, restore the day even when the browser retained a different focus.
days[2].focus();
windowEvents.pageshow();
selected(days[8]);
assert.equal(focused, days[8]);
assert.equal(scrolledTo, days[8]);
location.hash = '#listening-2026-03-22';
windowEvents.hashchange();
selected(days[0]);
for (const hash of ['#listening-2026-04-01', '#other', '']) {
  location.hash = hash;
  windowEvents.hashchange();
  selected(days[0]);
}
