import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { LABELS, PRICE_MOVE_NOTE, R_NOTE, formatPriceMove, formatR, openPositionView, toCardPosition } from "./openPositions.js";

const src = (p) => readFileSync(new URL(p, import.meta.url), "utf8");
const long = { id: "a", pair: "BTC/USDT", side: "long", entry_price: 100, quantity: 2, stop_loss_price: 99, initial_stop_price: 90, status: "open", opened_at: "2026-12-01T10:00:00Z", protected: true };
const short = { id: "b", pair: "ETH/USDT", side: "short", entry_price: 50, quantity: 4, stop_loss_price: 52, initial_stop_price: 55, status: "open", opened_at: "2026-12-01T10:00:00Z", protected: true };

test("the labels, word for word", () => {
  assert.deepEqual(LABELS, {
    pair: "Pair",
    entry: "Entry price",
    current: "Current price",
    stop: "Stop",
    unrealised: "Unrealised result",
    priceMove: "Price move since entry",
    r: "Result in R",
  });
  assert.equal(PRICE_MOVE_NOTE, "Price move is the change in the price of the pair since your entry. It is not a return on your account.");
  assert.equal(R_NOTE, "1 R is the distance from your entry to the stop the trade started with.");
});

test("a long: the result, the price move and R follow the price", () => {
  const v = openPositionView(long, 105);
  assert.equal(v.pair, "BTC/USDT");
  assert.equal(v.unrealised, 10);          // (105 - 100) x 2
  assert.equal(v.priceMovePct, 5);          // 5 on 100
  assert.equal(v.r, 0.5);                   // 5 / |100 - 90|
  const down = openPositionView(long, 95);
  assert.equal(down.unrealised, -10);
  assert.equal(down.priceMovePct, -5);
  assert.equal(down.r, -0.5);
});

test("a short that fell shows a positive price move, a positive result and a positive R", () => {
  const v = openPositionView(short, 45);
  assert.equal(v.unrealised, 20);           // (50 - 45) x 4
  assert.equal(v.priceMovePct, 10);         // the price fell 10 percent: positive, because it favours the short
  assert.equal(v.r, 1);                     // 5 / |50 - 55|
  const up = openPositionView(short, 55);
  assert.equal(up.priceMovePct, -10);
  assert.equal(up.r, -1);
});

test("R is measured from the initial stop, not from the stop that has moved since", () => {
  const moved = { ...long, stop_loss_price: 101 };   // the stop is now above the entry
  assert.equal(openPositionView(moved, 105).r, 0.5);
});

test("what is not known stays empty: no price, no initial stop, no quantity", () => {
  const noPrice = openPositionView(long, null);
  assert.deepEqual([noPrice.current, noPrice.unrealised, noPrice.priceMovePct, noPrice.r], [null, null, null, null]);
  assert.equal(openPositionView(long, 0).current, null);
  const old = openPositionView({ ...long, initial_stop_price: null }, 105);
  assert.equal(old.r, null);
  assert.equal(old.priceMovePct, 5);
  assert.equal(openPositionView({ ...long, initial_stop_price: 100 }, 105).r, null);   // a zero distance gives no R
  assert.equal(openPositionView({ ...long, quantity: null }, 105).unrealised, null);
});

test("the formats", () => {
  assert.equal(formatPriceMove(1.234), "+1.23%");
  assert.equal(formatPriceMove(-0.4), "-0.40%");
  assert.equal(formatPriceMove(0), "0.00%");
  assert.equal(formatPriceMove(null), "-");
  assert.equal(formatR(0.454), "+0.45 R");
  assert.equal(formatR(-1), "-1.00 R");
  assert.equal(formatR(0), "0.00 R");
  assert.equal(formatR(null), "-");
});

test("the card position carries the pair, the price move and R", () => {
  const p = toCardPosition(short, 45);
  assert.equal(p.pair, "ETH/USDT");
  assert.equal(p.price_move_pct, 10);
  assert.equal(p.r_result, 1);
  assert.equal(p.unrealized_pnl, 20);
  assert.equal(p.stop_loss_price, 52);
});

test("the Positions page shows the pair, the price move and R for every open trade, labelled as price move, and no balance", () => {
  const card = src("../components/dashboard/PositionCard.jsx");
  const page = src("../pages/Positions.jsx");
  assert.ok(card.includes("LABELS.priceMove") && card.includes("LABELS.r") && card.includes("PRICE_MOVE_NOTE") && card.includes("R_NOTE"));
  assert.ok(card.includes("LABELS.pair") || card.includes("position.pair"), "the pair is shown");
  assert.ok(card.includes("formatPriceMove(") && card.includes("formatR("));
  assert.ok(page.includes("useOpenPositions") && page.includes("toCardPosition(") && !page.includes("tradeToPosition(t, live)"), "every trade gets its own price, not the one of the oldest trade");
  for (const text of [card, page, src("./openPositions.js")]) assert.ok(!/balance/i.test(text), "no account balance on this page");
  assert.ok(src("../components/dashboard/useOpenPositions.js").includes("/account/positions/prices") && src("../components/dashboard/useOpenPositions.js").includes("PRICE_POLL_SECONDS"));
});
