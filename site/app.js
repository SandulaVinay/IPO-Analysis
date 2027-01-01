// Renders state/site.json. All text from the data file is inserted as text, never as HTML.
"use strict";

const REPO = "SandulaVinay/IPO-Analysis";
const BASE = document.querySelector('meta[name="data-base"]').content;
const CALLS = { APPLY: "Apply", AVOID: "Avoid", NEUTRAL: "Neutral", WAIT: "Wait", NO_RATING: "No rating" };
const VIEWS = { STRONG: ["Strong quarter", "up"], WEAK: ["Weak quarter", "down"], MIXED: ["Mixed quarter", ""], NO_VIEW: ["Results filed", ""] };
const $ = (id) => document.getElementById(id);

/** Build an element: el("p", {class: "x"}, "text", child). Null children are skipped. */
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}
const link = (url, text) => (/^https:\/\//.test(url || "") ? el("a", { href: url, target: "_blank", rel: "noopener" }, text) : el("span", {}, text));

// ---------- formatting (all dates are shown in India time)
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);
const rupees = (value, digits = 2) => (isNumber(value)
  ? `₹${value.toLocaleString("en-IN", { minimumFractionDigits: Number.isInteger(value) ? 0 : digits, maximumFractionDigits: digits })}` : "–");
const crore = (value) => (isNumber(value) ? `${value < 0 ? "−" : ""}₹${Math.abs(value).toLocaleString("en-IN", { maximumFractionDigits: Math.abs(value) < 100 ? 1 : 0 })} Cr` : "–");
const percent = (value) => (isNumber(value) ? `${value > 0 ? "+" : value < 0 ? "−" : ""}${Math.abs(value).toFixed(1)}%` : "–");
const tone = (value) => (value > 0 ? "up" : value < 0 ? "down" : "");
const asDate = (value) => new Date(/^\d{4}-\d{2}-\d{2}$/.test(value) ? `${value}T09:00:00+05:30` : value);
const format = (options) => new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", ...options });
const dayFormat = format({ day: "numeric", month: "short" });
const quarterFormat = format({ month: "short", year: "numeric" });
const monthFormat = format({ month: "short", year: "2-digit" });
const stampFormat = format({ day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
const day = (value) => (value ? dayFormat.format(asDate(value)) : "–");
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
const shortName = (name) => String(name).replace(/[\s,]+(limited|ltd)\.?$/i, "");

// ---------- small browser storage; the page still works if it is blocked
const store = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage blocked */ } },
};

async function load(name) {
  // The minute in the address avoids an old copy held by the browser or GitHub's cache.
  const response = await fetch(`${BASE}${name}?v=${Math.floor(Date.now() / 60000)}`);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

let site = null;
let loadedAt = 0;
const expanded = { feed: false, bars: false, ipos: false, filings: {}, factors: {} };  // kept when newer data arrives

// NSE and BSE each count their own bids. BSE also publishes the total of both, for main-board issues.
function bidsText(ipo) {
  const own = isNumber(ipo.subscription) ? `${ipo.subscription}x on ${ipo.subscription_on || "NSE"}` : "";
  if (isNumber(ipo.subscription_both)) return `${ipo.subscription_both}x in all${own ? ` (${own})` : ""}`;
  return own || "Not known";
}

// ---------- top band
const UNRATED = { score: null, view: "NO_RATING", reason: "The rating is being worked out.", factors: [] };
const ratingOf = (ipo) => ipo.rating || UNRATED;

function renderTop() {
  const open = site.ipos.filter((ipo) => ipo.phase === "open");
  const upcoming = site.ipos.filter((ipo) => ipo.phase === "upcoming");
  const count = (view) => open.filter((ipo) => ratingOf(ipo).view === view).length;
  const calls = ["APPLY", "WAIT", "AVOID"].filter(count).map((view) => `${count(view)} ${CALLS[view]}`);
  $("headline").textContent = open.length
    ? `${plural(open.length, "IPO")} open now${calls.length ? `: ${calls.join(", ")}` : ""}`
    : upcoming.length ? `No IPO is open. ${plural(upcoming.length, "IPO")} coming up` : "No IPO is open right now";
  const prices = site.price_date ? ` Share prices are the ${day(site.price_date)} close.` : "";
  $("updated").textContent = `Checked ${stampFormat.format(new Date(site.generated_at))}, India time.${prices}`;
}

// ---------- latest IPOs
const MARKS = { true: ["✓", "Good: "], false: ["✕", "Weak: "], null: ["•", ""] };
const compact = (value) => `${value < 0 ? "−" : ""}${Math.abs(value).toLocaleString("en-IN", { maximumFractionDigits: Math.abs(value) < 100 ? 1 : 0 })}`;
const yearName = (item) => (item.months === 12 ? `FY${String(item.year).slice(2)}`
  : `${item.months} months to ${monthFormat.format(new Date(Date.UTC(item.year, item.month - 1, 15)))}`);

/** Columns for one measure, each with its value. Losses hang below the line. */
function columnChart(title, years, key) {
  const shown = years.filter((item) => isNumber(item[key]));
  if (shown.length < 2) return null;
  const HEIGHT = 110, LABEL = 20;
  const values = shown.map((item) => item[key]);
  const top = Math.max(0, ...values), low = Math.min(0, ...values);
  const scale = HEIGHT / (top - low || 1);
  const below = low < 0 ? LABEL : 0;  // room for the values of losses
  const base = below + -low * scale;
  const columns = shown.map((item) => {
    const value = item[key], size = Math.max(2, Math.abs(value) * scale);
    const bar = el("i", { class: `${value < 0 ? "loss" : ""}${item.months < 12 ? " part" : ""}` });
    bar.style.cssText = `height:${size}px;bottom:${value < 0 ? base - size : base}px`;
    const label = el("b", {}, compact(value));
    label.style.bottom = `${value < 0 ? base - size - LABEL : base + size + 1}px`;
    return el("div", { title: `${yearName(item)}: ${crore(value)}` }, el("div", { class: "slot" }, bar, label), el("span", {}, yearName(item)));
  });
  const plot = el("div", { class: "columns" }, columns);
  plot.style.setProperty("--base", `${base}px`);
  plot.style.setProperty("--tall", `${HEIGHT + LABEL + below}px`);
  return el("figure", { class: "chart" }, el("figcaption", {}, title, el("small", {}, " ₹ crore")), plot);
}

/** A few labelled bars that compare this company with something. */
function compareBars({ title, unit, rows }) {
  const text = (value) => (unit === "crore" ? crore(value) : unit === "%" ? `${compact(value)}%` : `${compact(value)} ${unit}`);
  const most = Math.max(...rows.map(([, value]) => Math.abs(value))) || 1;
  return el("figure", { class: "chart" }, el("figcaption", {}, title),
    el("div", { class: "compare" }, rows.map(([label, value, own]) => {
      const bar = el("i", { class: value < 0 ? "loss" : own ? "" : "other" });
      bar.style.width = `${Math.abs(value) / most * 100}%`;
      return el("div", {}, el("span", {}, label), el("div", {}, bar), el("b", { class: "num" }, text(value)));
    })));
}

function financeCharts(ipo) {
  const years = ipo.years || [];
  const charts = [["Revenue", "revenue_cr"], ["Profit", "profit_cr"], ["Cash from the business", "cash_cr"]]
    .map(([title, key]) => columnChart(title, years, key)).filter(Boolean);
  if (!charts.length) return null;
  const last = years.filter((item) => item.months === 12).pop();
  return [el("div", { class: "charts" }, charts), el("p", { class: "note" }, `FY${String(last.year).slice(2)} is the year to March ${last.year}.`)];
}

function factorRow(ipo, factor) {
  const key = `${ipo.symbol} ${factor.key}`;
  const scored = isNumber(factor.score);
  const fill = el("i", { class: factor.score >= 7 ? "high" : factor.score <= 4 ? "low" : "" });
  fill.style.width = `${(factor.score || 0) * 10}%`;
  return el("details", {
    class: "factor", open: Boolean(expanded.factors[key]),
    ontoggle: (event) => { expanded.factors[key] = event.target.open; },
  },
  el("summary", {},
    el("span", { class: "factor-name" }, factor.name),
    el("span", { class: "meter", "aria-hidden": "true" }, scored ? fill : null),
    el("span", { class: "factor-score num" }, scored ? `${factor.score}/10` : "No score"),
    el("span", { class: "factor-reason" }, factor.reason)),
  el("div", { class: "factor-body" },
    factor.key === "finance" ? financeCharts(ipo) : null,
    factor.bars ? compareBars(factor.bars) : null,
    factor.points.length ? el("ul", { class: "points" }, factor.points.map((point) => {
      const [mark, word] = MARKS[point.good] || MARKS.null;
      return el("li", { class: point.good === true ? "good" : point.good === false ? "bad" : "" },
        el("span", word ? { role: "img", "aria-label": word } : { "aria-hidden": "true" }, mark), el("div", {}, point.text));
    })) : null,
    factor.page && ipo.prospectus
      ? el("p", { class: "note" }, "From ", link(ipo.prospectus, "the prospectus"), `, PDF page ${factor.page}.`) : null));
}

function ipoStatus(ipo) {
  const when = { open: `Open until ${day(ipo.closes)}`, upcoming: `Opens ${day(ipo.opens)}`, closed: `Closed ${day(ipo.closes)}, not listed yet` }[ipo.phase]
    || `Listed ${day(ipo.listed_on)}`;
  return `${when}. ${ipo.kind}, ${ipo.exchange}`;
}

function ipoCard(ipo) {
  const rating = ratingOf(ipo);
  const fact = (label, value, look) => el("div", {}, el("dt", {}, label), el("dd", { class: look || null }, value));
  const band = isNumber(ipo.price_low) && ipo.price_low !== ipo.price_high ? `${rupees(ipo.price_low, 0)}–${ipo.price_high.toLocaleString("en-IN")}` : rupees(ipo.price_high, 0);
  return el("article", { class: "ipo" },
    el("header", {},
      el("div", {}, el("h3", {}, link(ipo.url, shortName(ipo.name))), el("p", {}, ipoStatus(ipo))),
      el("div", { class: "score" }, isNumber(rating.score) ? [el("b", {}, rating.score.toFixed(1)), el("span", {}, "out of 10"), el("span", {}, "Indicative")] : el("span", {}, "Not rated"))),
    el("div", { class: "verdict" }, el("span", { class: `call ${rating.view}` }, CALLS[rating.view]), el("p", {}, rating.reason)),
    rating.summary ? el("p", {}, rating.summary) : null,
    ipo.about ? el("p", { class: "about" }, `In its own words: “${ipo.about}.”`) : null,
    el("dl", { class: "facts" },
      fact("Price band", band),
      fact("Issue size", crore(ipo.size_cr)),
      fact("Bids", bidsText(ipo)),
      isNumber(ipo.vs_issue_pct)
        ? fact("Price now", `${rupees(ipo.price_now)}, ${percent(ipo.vs_issue_pct)}`, tone(ipo.vs_issue_pct))
        : fact("Expected listing gain", isNumber(ipo.expected_gain_pct) ? percent(ipo.expected_gain_pct) : "Not known")),
    rating.factors.length ? el("div", { class: "factors" }, rating.factors.map((factor) => factorRow(ipo, factor))) : null);
}

function renderIpos(all = expanded.ipos) {
  const order = { open: 0, upcoming: 1, closed: 2, listed: 3 };
  const date = (ipo) => (ipo.phase === "listed" ? ipo.listed_on || ipo.closes : ipo.phase === "upcoming" ? ipo.opens : ipo.closes);
  const sorted = [...site.ipos].sort((a, b) => order[a.phase] - order[b.phase]
    || (a.phase === "open" || a.phase === "upcoming" ? date(a).localeCompare(date(b)) : date(b).localeCompare(date(a))));
  const waiting = sorted.filter((ipo) => ipo.phase !== "listed").length;
  const shown = all ? sorted : sorted.slice(0, Math.max(6, waiting));
  $("ipo-cards").replaceChildren(...(shown.length ? shown.map(ipoCard) : [el("p", {}, "No IPO in the last 60 days.")]));
  $("ipos-more").hidden = all || sorted.length <= shown.length;
  $("ipos-more").textContent = `Show all ${sorted.length} from the last 60 days`;
}

// ---------- what's new
// Headings that name a type of form. The filing's own words are more useful when it has any.
const GENERIC_TITLES = /^(general )?updates?$|^general$|^others$|^press release( \/ media release)?$|^award of order|^awarding of order|^bagging\/receiving of order/i;
const filingTitle = (filing) => filing.brief?.what || (filing.detail && GENERIC_TITLES.test(filing.title) ? filing.detail : filing.title);
const TONES = { good: "Good", bad: "Bad", neutral: "Neutral", unclear: "Unclear" };
// A filing below this weight is paperwork or an update that changes little. See src/website/briefs.py.
const matters = (filing) => !filing.brief || filing.brief.weight >= 5;
const tagText = (flag) => (flag?.label ? `${TONES[flag.tone]}: ${flag.label}` : TONES[flag?.tone] || "");

const goodOrBad = (flag) => flag && { tone: flag.tone, label: tagText(flag) };

function feedItems() {
  const items = [];
  const push = (at, who, text, url, flag) => at && items.push({ at: asDate(at), who, text, url, flag });
  for (const ipo of site.ipos) {
    if (ipo.phase === "open") {
      const { view, score } = ratingOf(ipo);
      push(ipo.opens, shortName(ipo.name), `IPO is open until ${day(ipo.closes)}.${isNumber(score) ? ` Rated ${score} out of 10.` : ""}`, ipo.url,
        view === "APPLY" ? { tone: "good", label: "Apply" } : view === "AVOID" ? { tone: "bad", label: "Avoid" } : null);
    } else if (ipo.phase === "listed" && ipo.listed_on) {
      push(ipo.listed_on, shortName(ipo.name), `listed. Now ${rupees(ipo.price_now)}, ${percent(ipo.vs_issue_pct)} against the issue price.`, ipo.url);
    }
  }
  for (const stock of site.watchlist) {
    const result = stock.results;
    if (result) {
      const [label, look] = VIEWS[result.view] || VIEWS.NO_VIEW;
      push(result.filed_at, stock.name, `filed quarterly results. ${result.reason}`, result.url,
        look ? { tone: look === "up" ? "good" : "bad", label } : null);
    }
    for (const filing of (stock.filings || []).filter(matters)) push(filing.at, stock.name, filingTitle(filing), filing.url, goodOrBad(filing.brief || filing.flag));
    for (const item of stock.news || []) push(item.at, stock.name, item.title, item.url, goodOrBad(item.flag));
  }
  return items.sort((a, b) => b.at - a.at);
}

function renderFeed(all = expanded.feed) {
  // "New" is measured from the previous visit. A reload in the same tab does not reset it.
  let since = null;
  try { since = sessionStorage.getItem("since"); } catch { /* storage blocked */ }
  if (!since) {
    since = store.get("lastVisit", null) || new Date(Date.now() - 3 * 864e5).toISOString();
    try { sessionStorage.setItem("since", since); } catch { /* storage blocked */ }
  }
  store.set("lastVisit", new Date().toISOString());
  const items = feedItems();
  const cutoff = new Date(since);
  const fresh = items.filter((item) => item.at > cutoff).length;
  $("new-title").textContent = fresh ? `${plural(fresh, "update")} since ${dayFormat.format(cutoff)}` : `Nothing new since ${dayFormat.format(cutoff)}`;
  const shown = all ? items : items.slice(0, 8);
  $("feed").replaceChildren(...shown.map((item) => el("li", {},
    el("time", { datetime: item.at.toISOString() }, item.at > cutoff ? el("span", { class: "fresh", title: "New", role: "img", "aria-label": "New" }) : null, dayFormat.format(item.at)),
    el("div", {}, el("b", {}, item.who), " ", link(item.url, item.text)),
    el("span", { class: `tag ${item.flag?.tone || ""}` }, item.flag?.label || ""),
  )));
  $("feed-more").hidden = all || items.length <= shown.length;
  $("feed-more").textContent = `Show all ${items.length}`;
}

// ---------- recent IPOs
function renderBars(all = expanded.bars) {
  const listed = site.ipos.filter((ipo) => isNumber(ipo.vs_issue_pct))
    .sort((a, b) => (b.listed_on || b.closes).localeCompare(a.listed_on || a.closes));
  const shown = all ? listed : listed.slice(0, 12);
  const low = Math.min(0, ...shown.map((ipo) => ipo.vs_issue_pct));
  const high = Math.max(0, ...shown.map((ipo) => ipo.vs_issue_pct));
  const span = high - low || 1;
  const zero = (-low / span) * 100;
  $("bars").replaceChildren(...shown.map((ipo) => {
    const value = ipo.vs_issue_pct;
    const width = (Math.abs(value) / span) * 100;
    const fill = el("i", {});
    fill.style.cssText = `left:${value < 0 ? zero - width : zero}%;width:${width}%;background:var(--${value < 0 ? "down" : "up"}-bar)`;
    const track = el("div", { class: "track", "aria-hidden": "true" }, fill);
    track.style.setProperty("--zero", `${zero}%`);
    const { view, score, reason } = ratingOf(ipo);
    return el("div", { class: "bar", title: reason },
      el("div", { class: "name" }, link(ipo.url, shortName(ipo.name)),
        el("small", {}, `${rupees(ipo.price_now)} now, issued at ${rupees(ipo.price_high)}`)),
      track,
      el("div", { class: `pct num ${tone(value)}` }, percent(value)),
      el("span", { class: `call ${view}` }, isNumber(score) ? `${score.toFixed(1)} ${CALLS[view]}` : CALLS[view]));
  }));
  $("bars-more").hidden = all || listed.length <= shown.length;
  $("bars-more").textContent = `Show all ${listed.length}`;

  const lines = (site.rating_record || []).map((row) => `Rated ${row.band}: ${row.above_issue} of ${row.count} are above the issue price, ${percent(row.average_pct)} on average.`);
  const [best, ...others] = site.rating_record || [];
  const bestIsBehind = best && others.some((row) => row.average_pct > best.average_pct);
  $("track").textContent = listed.length
    ? `The rating and suggestion are on the right. ${lines.join(" ")} A rating describes the company, not the share price.${bestIsBehind ? " So far a high rating has not meant a higher price after listing." : ""}`
    : "No recent IPO has listed yet.";
}

// ---------- watchlist
/** When something worth reading last happened: an important filing, results or a news story. */
function lastUpdate(stock) {
  const times = [...(stock.filings || []).filter(matters), ...(stock.news || [])].map((item) => item.at);
  return [...times, stock.results?.filed_at].filter(Boolean).map((at) => +asDate(at)).reduce((a, b) => Math.max(a, b), 0);
}

function toggleRemove(stock) {
  if (stock.symbol in pending.remove) delete pending.remove[stock.symbol]; else pending.remove[stock.symbol] = stock.name;
  pending.sentAt = null;
  savePending();
}

/** The Remove button opens this: every stock on the list, A to Z. Press one to remove it, press again to keep it. */
function renderChips() {
  $("chips").replaceChildren(...[...site.watchlist].sort((a, b) => a.symbol.localeCompare(b.symbol)).map((stock) => {
    const leaving = stock.symbol in pending.remove;
    return el("li", {}, el("button", {
      type: "button", class: leaving ? "leaving" : null, "aria-pressed": String(leaving), title: stock.name, onclick: () => toggleRemove(stock),
    }, `${leaving ? "↺" : "✕"} ${stock.symbol}`));
  }));
}

const pending = store.get("pending", { add: {}, remove: {}, sentAt: null });
const savePending = () => { store.set("pending", pending); renderPending(); renderChips(); renderCards(); };
// A company only on BSE is requested by its six-digit code, because some BSE symbols mean another company on NSE.
const inList = (id) => site.watchlist.some((stock) => (/^\d{6}$/.test(id) ? stock.bse_code === id : stock.symbol === id));

/** What the company's latest important filing says, how big it is, and whether it is good or bad news. */
function briefBox(filing) {
  const { tone: look, verdict, what, facts, why } = filing.brief;
  return el("section", { class: `brief ${look}` },
    el("h4", {}, verdict),
    el("p", {}, what),
    facts.length ? el("dl", {}, facts.map(([label, value]) => el("div", {}, el("dt", {}, label), el("dd", {}, value)))) : null,
    el("p", {}, el("b", {}, "Why: "), why),
    el("small", {}, `${dayFormat.format(new Date(filing.at))}, indicative${filing.brief.from_heading ? ", from the heading only because the filing could not be read" : ""}. `,
      link(filing.url, "Read the filing")));
}

function itemList(items) {
  return el("ul", { class: "items" }, items.map((item) => el("li", {},
    link(item.url, item.title),
    el("small", {}, `${dayFormat.format(new Date(item.at))}${item.source ? `, ${item.source}` : ""}`,
      tagText(item.flag) ? el("span", { class: `tag ${item.flag.tone}` }, tagText(item.flag)) : null))));
}

function renderCards() {
  const leaving = (symbol) => symbol in pending.remove;
  const newest = [...site.watchlist].sort((a, b) => lastUpdate(b) - lastUpdate(a));
  const cards = newest.map((stock) => {
    const result = stock.results;
    const [label, look] = VIEWS[result?.view] || VIEWS.NO_VIEW;
    const main = (stock.filings || []).find((filing) => filing.brief && matters(filing));
    const others = (stock.filings || []).filter((filing) => filing !== main)
      .map((filing) => ({ ...filing, title: filingTitle(filing), flag: filing.brief || filing.flag }));
    const news = stock.news || [];
    return el("article", { class: `stock${leaving(stock.symbol) ? " leaving" : ""}` },
      el("header", {},
        el("div", {}, el("h3", {}, link(stock.url, stock.name)), el("p", {}, `${stock.symbol}, ${stock.exchange}${lastUpdate(stock) ? `. Updated ${dayFormat.format(lastUpdate(stock))}` : ""}`)),
        isNumber(stock.price)
          ? el("div", { class: "price num" }, rupees(stock.price), el("span", { class: tone(stock.change_pct) }, percent(stock.change_pct)))
          : null),
      main ? briefBox(main) : el("p", { class: "note" }, "No important filing in the last 30 days."),
      result
        ? el("div", { class: "quarter" },
          el("strong", { class: look }, result.quarter_ended ? `${label}, ${quarterFormat.format(asDate(result.quarter_ended))}` : `${label} ${day(result.filed_at)}`),
          isNumber(result.revenue_cr) ? el("p", {}, `Revenue ${crore(result.revenue_cr)}, profit ${crore(result.profit_cr)}`) : null,
          el("p", {}, result.reason, " ", link(result.url, "Open filing")))
        : el("p", { class: "quarter" }, "No quarterly results found yet."),
      stock.next_event ? el("p", {}, el("b", {}, `${day(stock.next_event.on)}: `), stock.next_event.purpose) : null,
      news.length ? itemList(news) : el("p", { class: "note" }, "No press news that matters in the last 2 weeks."),
      others.length
        ? el("details", {
          open: Boolean(expanded.filings[stock.symbol]),
          ontoggle: (event) => { expanded.filings[stock.symbol] = event.target.open; },
        }, el("summary", {}, `${plural(others.length, "other filing")} in the last 30 days`), itemList(others))
        : null,
      el("footer", {}, el("button", {
        type: "button", class: "quiet", onclick: () => toggleRemove(stock),
      }, leaving(stock.symbol) ? `Keep ${stock.symbol}` : `✕ Remove ${stock.symbol}`)));
  });
  $("cards").replaceChildren(...(cards.length ? cards : [el("p", {}, "Your watchlist is empty. Search above to add a company.")]));
}

function renderPending() {
  for (const symbol of Object.keys(pending.add)) if (inList(symbol)) delete pending.add[symbol];
  for (const symbol of Object.keys(pending.remove)) if (!inList(symbol)) delete pending.remove[symbol];
  const adds = Object.keys(pending.add);
  const removes = Object.keys(pending.remove);
  const box = $("pending");
  box.hidden = !adds.length && !removes.length;
  if (box.hidden) { pending.sentAt = null; return; }
  const label = (id) => (/^\d{6}$/.test(id) ? pending.add[id] : id);
  const summary = [adds.length ? `Add ${adds.map(label).join(", ")}` : "", removes.length ? `Remove ${removes.join(", ")}` : ""].filter(Boolean).join(". ");
  const title = `watchlist: ${[...adds.map((s) => `+${s}`), ...removes.map((s) => `-${s}`)].join(" ")}`;
  const body = "Created from the website. Press the green button to save. This request closes itself in a few minutes.";
  const url = `https://github.com/${REPO}/issues/new?title=${encodeURIComponent(title)}&body=${encodeURIComponent(body)}`;
  box.replaceChildren(
    el("p", {}, el("b", {}, `${summary}. `), pending.sentAt
      ? "Waiting for GitHub. If you pressed the green button there, this updates in about 5 minutes."
      : "Not saved yet. Saving opens GitHub, where you press the green button once."),
    el("button", { type: "button", onclick: () => { window.open(url, "_blank", "noopener"); pending.sentAt = Date.now(); savePending(); } },
      pending.sentAt ? "Open GitHub again" : "Save on GitHub"),
    el("button", { type: "button", class: "quiet", onclick: () => { Object.assign(pending, { add: {}, remove: {}, sentAt: null }); savePending(); } }, "Discard"));
}

let symbols = null;
let matches = [];
let active = 0;

async function search() {
  const query = $("search").value.trim().toLowerCase();
  if (query && !symbols) {
    try { symbols = (await load("symbols.json")).companies; } catch { symbols = null; }
  }
  if (query !== $("search").value.trim().toLowerCase()) return;
  const rank = ([symbol, name, code]) => {
    const s = symbol.toLowerCase(), n = name.toLowerCase();
    return s === query || code === query ? 0 : s.startsWith(query) ? 1 : n.startsWith(query) ? 2 : n.includes(` ${query}`) ? 3 : 9;
  };
  matches = !query || !symbols ? [] : symbols.map((row) => [rank(row), row]).filter(([score]) => score < 9)
    .sort((a, b) => a[0] - b[0] || a[1][1].length - b[1][1].length).slice(0, 6).map(([, row]) => row);
  active = 0;
  showMatches(query);
}

function showMatches(query) {
  const list = $("matches");
  list.hidden = !query;
  $("search").setAttribute("aria-expanded", String(Boolean(query)));
  if (!query) return;
  if (!matches.length) {
    list.replaceChildren(el("li", {}, symbols ? "No listed company matches that." : "The company list could not be loaded. Try again shortly."));
    return;
  }
  list.replaceChildren(...matches.map(([symbol, name, code], index) => el("li", {
    role: "option", "aria-selected": String(index === active), onmousedown: (event) => { event.preventDefault(); choose(index); },
  }, name, el("span", {}, code ? `${symbol}, BSE` : symbol), el("b", {}, inList(code || symbol) ? "On your list" : "+ Add"))));
}

function choose(index) {
  const match = matches[index];
  if (!match) return;
  const [symbol, name, code] = match;
  const id = code || symbol;
  if (!code || inList(code)) delete pending.remove[symbol];
  if (!inList(id)) { pending.add[id] = name; pending.sentAt = null; }
  $("search").value = "";
  matches = [];
  showMatches("");
  savePending();
}

$("search").addEventListener("input", search);
$("remove-button").addEventListener("click", () => {
  const show = $("chips").hidden;
  $("chips").hidden = !show;
  $("remove-button").setAttribute("aria-expanded", String(show));
});
$("add-button").addEventListener("mousedown", (event) => event.preventDefault());  // keeps the matches open
$("add-button").addEventListener("click", () => { if (matches.length) choose(active); else $("search").focus(); });
$("search").addEventListener("blur", () => showMatches(""));
$("search").addEventListener("keydown", (event) => {
  if (event.key === "Escape") showMatches("");
  if (!matches.length) return;
  if (event.key === "Enter") { event.preventDefault(); choose(active); }
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    active = (active + (event.key === "ArrowDown" ? 1 : matches.length - 1)) % matches.length;
    showMatches($("search").value.trim());
  }
});
$("feed-more").addEventListener("click", () => { expanded.feed = true; renderFeed(); });
$("ipos-more").addEventListener("click", () => { expanded.ipos = true; renderIpos(); });
$("bars-more").addEventListener("click", () => { expanded.bars = true; renderBars(); });

// ---------- rules
function renderRules() {
  const rule = site.rules;
  const block = (title, lines) => el("div", {}, el("h3", {}, title), el("ul", {}, lines.map(([word, text]) => el("li", {}, el("b", {}, `${word}: `), text))));
  $("rules-text").replaceChildren(
    block("IPO suggestion", [
      ["Apply", `rated ${rule.good_from} or more, and the grey market points to a gain of ${rule.apply_min_gain_pct}% or more, and bids reach ${rule.apply_min_subscription_times}x. All three are needed.`],
      ["Wait", "rated well, but bidding has not shown yet if a listing gain is likely. Look again on the last day."],
      ["Neutral", "only some of these are true."],
      ["Avoid", `rated under ${rule.avoid_below}, or the grey market points to a loss.`],
      ["No rating", "the prospectus figures could not be read safely. Nothing is guessed."],
    ]),
    block("IPO rating out of 10", [
      ["Weights", `${(rule.weights || []).map(([name, weight]) => `${name} ${weight}%`).join(", ")}. A line without data is left out.`],
      ["Older IPOs", "rated now, from the same prospectus and the final bids. The rating was not shown while they were open."],
      ["Telegram", "still uses its own simpler rule: grey-market gain and bids only. So the two can differ."],
    ]),
    block("Quarterly results", [
      ["Strong", `revenue up ${rule.strong_revenue_yoy_pct}% and profit up ${rule.strong_profit_yoy_pct}% or more against the same quarter last year.`],
      ["Weak", `a loss, or profit down ${Math.abs(rule.weak_profit_yoy_pct)}% or more.`],
      ["Mixed", "anything in between."],
    ]),
    block("Good or bad news", [
      ["How it is decided", "fixed rules read the company's filing, or the headline for press news. They can be wrong, so open the filing before you act."],
      ["Order size", "compared with the latest quarter's revenue. Under 10% is small. 50% or more is large."],
      ["Neutral", "the effect depends on what happens next."],
      ["Unclear", "the rules cannot tell."],
      ["Not advice", "a label describes the news for the company. It does not say buy or sell."],
    ]));
  $("problems").textContent = site.problems.length ? `Not refreshed this time: ${site.problems.join("; ")}.` : "";
}

async function refresh() {
  const latest = await load("site.json");
  loadedAt = Date.now();
  if (site?.generated_at === latest.generated_at) return;
  site = latest;
  renderTop();
  renderIpos();
  renderFeed();
  renderBars();
  renderPending();
  renderChips();
  renderCards();
  renderRules();
}

refresh().catch(() => {
  $("headline").textContent = "The data could not be loaded";
  $("updated").textContent = "Check your connection and reload the page. If it keeps failing, the last update on GitHub may not have finished.";
});
// An open page looks for newer data every 5 minutes and when you return to it.
// While a watchlist change is on its way, it looks once a minute.
function lookForUpdates() {
  const wait = pending.sentAt ? 55000 : 290000;
  if (!document.hidden && Date.now() - loadedAt > wait) refresh().catch(() => {});
}
setInterval(lookForUpdates, 60000);
document.addEventListener("visibilitychange", lookForUpdates);
