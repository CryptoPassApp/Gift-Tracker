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
    extractFunction("normalizeBackendSignal", "        async function tryBackendDemo()"),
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
