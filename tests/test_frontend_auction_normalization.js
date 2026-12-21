"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const htmlPath = path.join(__dirname, "..", "static", "index.html");
const html = fs.readFileSync(htmlPath, "utf8");

function extractFunction(name, nextDeclaration) {
    const start = html.indexOf(`function ${name}(raw) {`);
    assert.notEqual(start, -1, `${name} exists in index.html`);
    const end = html.indexOf(nextDeclaration, start);
    assert.notEqual(end, -1, `end marker for ${name} exists in index.html`);
    return html.slice(start, end);
}

const source = [
    extractFunction("normalizeSignal", "        async function loadRealData()"),
    extractFunction("normalizeBackendSignal", "        async function updateTonUsdRate()"),
    "globalThis.normalizers = { normalizeSignal, normalizeBackendSignal };",
].join("\n");
const context = { Date, isNaN };
vm.runInNewContext(source, context, { filename: htmlPath });

const auction = {
    gift_name: "Desk Calendar",
    lot_number: "#123",
    created_at: "2026-11-18T12:00:00Z",
    is_auction: true,
    auction_end_ts: 1795000000,
};
for (const normalize of Object.values(context.normalizers)) {
    const normalized = normalize(auction);
    assert.equal(normalized.is_auction, true);
    assert.equal(normalized.auction_end_ts, auction.auction_end_ts);

    const regular = normalize({ ...auction, is_auction: false, auction_end_ts: null });
    assert.equal(regular.is_auction, false);
    assert.equal(regular.auction_end_ts, null);

    const legacy = normalize({ ...auction, is_auction: undefined, auction_end_ts: undefined });
    assert.equal(legacy.is_auction, false);
    assert.equal(legacy.auction_end_ts, null);
}

console.log("Frontend auction normalization: 2 normalizers passed");


function block(start, end) {
    const index = html.indexOf(start);
    const limit = html.indexOf(end, index);
    assert.ok(index >= 0 && limit > index, start);
    return html.slice(index, limit);
}

const now = Date.now();
const timer = { dataset: { end: String(now / 1000 + 3600) } };
const listing = { dataset: { ts: String(now - 120000) } };
const state = { feed: [
    { ...auction, auction_end_ts: now / 1000 - 1 },
    { ...auction, auction_end_ts: now / 1000 + 3600 },
    { ...auction, auction_end_ts: null },
    { is_auction: false },
] };
let renders = 0;
const ui = {
    state, Date, $$: () => [timer, listing],
    renderFeed: () => renders++, updateSniperStats: () => {},
    timeAgo: () => "возраст",
};
vm.runInNewContext([
    block("function isCurrentLot(", "function feedMatchesFilter("),
    block("function auctionTimeLeft(", "function dealCardHTML("),
    block("function refreshCardTimes()", "setInterval(refreshCardTimes"),
    "refreshCardTimes(); refreshCardTimes();",
].join("\n"), ui);
assert.equal(state.feed.length, 3);
assert.equal(renders, 1);
assert.match(timer.textContent, /^до конца/);
assert.equal(listing.textContent, "возраст");
assert.ok(!html.includes("makeDemoSignal") && !html.includes("initDemoFloors"));

async function offlineRecovery() {
    const elements = {};
    const offline = {
        state: { lang: "ru" },
        $: id => elements[id] ||= {},
        clearTimeout: () => {},
        setTimeout: (retry, delay) => { assert.equal(delay, 10000); return retry; },
        loadRealData: async () => { throw new Error("offline"); },
        startRealPolling: () => { offline.started = true; },
    };
    vm.runInNewContext(block("let connecting = false;", "function boot()"), offline);
    await offline.connectMarket();
    assert.equal(offline.started, undefined);
    assert.equal(elements["#marketRetry"].hidden, false);
    assert.equal(offline.state.demo, undefined);
    offline.loadRealData = async () => {};
    await offline.state.reconnect();
    assert.equal(offline.started, true);
    assert.equal(elements["#marketStatus"].hidden, true);
}
offlineRecovery().catch(err => { console.error(err); process.exitCode = 1; });
