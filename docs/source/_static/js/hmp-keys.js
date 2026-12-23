// The search of the keys of a project file. `find` ranks the records of keys.json, which the build
// writes from the options classes. The page of the parameters and the search page of the site use it.

const MOST = 40; // results shown at once

// -- ranking ---------------------------------------------------------------------------------------

const EMPTY = new Set("a an and by for from in is of on or per the to with".split(" "));
const plain = (text) => (text || "").toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "");
const stem = (word) => (word.length > 3 && word.endsWith("s") && !word.endsWith("ss") ? word.slice(0, -1) : word);
const wordsOf = (text) => plain(text).split(/[^a-z0-9]+/).filter(Boolean).map(stem);

// The records of keys.json with their words cut once.
export function prepare(records) {
  return records.map((record) => {
    const whole = plain(record.path);
    const last = whole.split(".").pop();
    return {
      ...record,
      whole,
      last,
      name: wordsOf(last),
      parts: wordsOf(record.path),
      other: wordsOf(record.words),
      text: wordsOf(`${record.says} ${record.form || ""} ${record.line || ""}`),
    };
  });
}

// 1 for the word itself, less for its first letters, 0 when the list does not hold it.
function holds(list, word) {
  if (list.includes(word)) return 1;
  return word.length > 2 && list.some((one) => one.startsWith(word)) ? 0.6 : 0;
}

// What each word finds in a record, 0 for a word it does not hold.
function finds(record, asked) {
  return asked.map((word) => {
    const early = 1 - record.text.findIndex((one) => one.startsWith(word)) / record.text.length;
    const inText = holds(record.text, word);
    return Math.max(
      40 * holds(record.name, word), 30 * holds(record.other, word), 25 * holds(record.parts, word),
      inText && 10 * inText + 8 * early,
    );
  });
}

// How well one record answers a query. 0 when it holds less than `share` of the words.
function score(record, query, asked, share) {
  if (record.whole === query) return 1000;
  let sum = 0;
  if (record.last === query) sum += 500;
  else if (record.whole.startsWith(query) || record.whole.endsWith(`.${query}`)) sum += 300;
  if (asked.length && asked.every((word) => record.other.includes(word))) sum += 400;
  const found = finds(record, asked);
  if (!sum && (!asked.length || found.filter(Boolean).length < share * asked.length)) return 0;
  sum += found.reduce((a, b) => a + b, 0);
  // the place that describes a key, a key of a study and a short path come first
  sum -= record.copy_of ? 12 : 0;
  sum -= record.level === "dev" ? 6 : record.level === "expert" ? 2 : 0;
  return Math.max(sum - record.whole.split(".").length, 0.1);
}

// The records that hold every word of the query, the best first. When no record does, the ones
// that hold half of the words.
export function find(records, text, { level = "all", section = "" } = {}) {
  const query = plain(text).trim().replace(/^\[+|\]+$/g, "");
  const words = wordsOf(query);
  const asked = words.filter((word) => !EMPTY.has(word)).length ? words.filter((word) => !EMPTY.has(word)) : words;
  const kept = records.filter(
    (r) => (level === "all" || r.level === level) && (!section || r.whole.split(".")[0] === section),
  );
  if (!query) return level === "all" && !section ? [] : kept.filter((r) => !r.copy_of);
  for (const share of [1, 0.5]) {
    const found = kept
      .map((record) => [score(record, query, asked, share), record])
      .filter(([value]) => value > 0)
      .sort((a, b) => b[0] - a[0]);
    if (found.length) return found.map(([, record]) => record);
  }
  return [];
}

// -- the page --------------------------------------------------------------------------------------

function element(name, className, text) {
  const out = document.createElement(name);
  if (className) out.className = className;
  if (text) out.textContent = text;
  return out;
}

export function resultOf(record, root) {
  const item = element("li", "hmp-result");
  const link = element("a");
  link.href = root + record.url;
  const cut = record.path.lastIndexOf(".") + 1;
  const path = element("code");
  path.append(element("span", "hmp-above", record.path.slice(0, cut)), record.path.slice(cut));
  link.append(path);
  item.append(link);
  if (record.level !== "user") item.append(element("span", `hmp-level ${record.level}`, record.level));
  if (record.which) item.append(element("span", "hmp-which", record.which));
  if (record.line) item.append(element("code", "hmp-line", record.line));
  item.append(element("p", "", record.says || ""));
  return item;
}

async function explore(box, root) {
  const records = prepare(await (await fetch(`${root}_static/keys.json`)).json());
  const [input, section] = [box.querySelector("input[type=search]"), box.querySelector("select")];
  const [found, list] = [box.querySelector(".hmp-found"), box.querySelector(".hmp-results")];
  const sections = document.querySelector(".hmp-sections");
  for (const name of new Set(records.map((r) => r.path.split(".")[0]))) section.append(new Option(`[${name}]`, name));

  // the search lives in the address, so it can be sent to someone, and nothing is remembered
  const asked = new URLSearchParams(location.search);
  input.value = asked.get("q") || "";
  section.value = asked.get("section") || "";
  const wanted = box.querySelector(`input[name=level][value="${asked.get("level") || "all"}"]`);
  if (wanted) wanted.checked = true;

  let shown = MOST;
  const show = () => {
    const level = box.querySelector("input[name=level]:checked").value;
    const filters = { level, section: section.value };
    const results = find(records, input.value, filters);
    const idle = !input.value.trim() && level === "all" && !section.value;
    if (sections) sections.hidden = !idle;
    list.replaceChildren(...results.slice(0, shown).map((record) => resultOf(record, root)));
    found.textContent = "";
    if (!idle) {
      const others = level === "all" ? 0 : find(records, input.value, { ...filters, level: "all" }).length - results.length;
      found.textContent = `${results.length} key${results.length === 1 ? "" : "s"}`;
      if (others > 0 && input.value.trim()) found.textContent += `, ${others} more at the other levels`;
      if (results.length > shown) {
        const more = element("button", "hmp-more", "show more");
        more.type = "button";
        more.onclick = () => { shown += 200; show(); };
        found.append(", ", more);
      }
    }
    const url = new URL(location);
    for (const [name, value] of [["q", input.value.trim()], ["level", level === "all" ? "" : level], ["section", section.value]]) {
      if (value) url.searchParams.set(name, value);
      else url.searchParams.delete(name);
    }
    history.replaceState(null, "", url);
  };
  box.addEventListener("input", () => { shown = MOST; show(); });
  box.hidden = false;
  show();
}

// A link to a key inside a closed group opens the group.
function reveal() {
  const target = document.getElementById(decodeURIComponent(location.hash.slice(1)));
  const group = target && target.closest("details");
  if (group && !group.open) {
    group.open = true;
    target.scrollIntoView();
  }
}

if (typeof document !== "undefined") {
  const root = document.documentElement.dataset.content_root || "./";
  const box = document.querySelector("[data-hmp-keys]");
  if (box) explore(box, root);
  reveal();
  window.addEventListener("hashchange", reveal);
}
