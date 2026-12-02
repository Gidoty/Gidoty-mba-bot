import assert from "node:assert/strict";
import test from "node:test";

import { closedLine, partialView } from "./partialClose.js";
import { positionView } from "./position.js";
import { openPositionView, toCardPosition } from "./openPositions.js";

// The live trade from the report: long, original 0.04, entry 562.06, level 1 filled 0.01 at 571.77, remaining 0.03, stop 563.30.
const live = { side: "long", entry_price: 562.06, stop_loss_price: 563.3, quantity: 0.04, original_quantity: 0.04, remaining_quantity: 0.03, closed_quantity: 0.01, banked_pnl: 0.01 * (571.77 - 562.06) };
const close = (a, b) => assert.ok(Math.abs(a - b) < 1e-9, `${a} vs ${b}`);

test("long with one closed part: open quantity, banked, unrealised, total and result if stopped", () => {
  const v = partialView(live, 566);
  assert.equal(v.hasPartial, true);
  close(v.openQty, 0.03);
  close(v.banked, 0.0971);
  close(v.unrealised, 0.03 * (566 - 562.06));
  close(v.total, 0.0971 + 0.03 * (566 - 562.06));
  close(v.ifStopped, 0.0971 + 0.03 * (563.3 - 562.06)); // the stop is above entry: the banked part plus a small gain
  assert.equal(closedLine(v), "Original 0.04, closed so far 0.01");
});

test("short flips the sign of the open part and of the banked part's own number as given", () => {
  const short = { side: "short", entry_price: 100, stop_loss_price: 98, quantity: 4, remaining_quantity: 3, closed_quantity: 1, banked_pnl: 1 * (100 - 95) };
  const v = partialView(short, 97);
  close(v.unrealised, 3 * 3);
  close(v.total, 5 + 9);
  close(v.ifStopped, 5 + 3 * 2);
});

test("all closed: nothing open, no negative quantity, no NaN", () => {
  const v = partialView({ side: "long", entry_price: 100, stop_loss_price: 100, quantity: 4, remaining_quantity: -0.0001, closed_quantity: 4, banked_pnl: 8 }, 120);
  assert.equal(v.openQty, 0);
  assert.equal(v.unrealised, 0);
  close(v.total, 8);
  close(v.ifStopped, 8);
});

test("the new fields missing (older API, or nothing closed): today's values", () => {
  const old = { side: "long", entry_price: 562.06, stop_loss_price: 563.3, quantity: 0.04 };
  const v = partialView(old, 566);
  assert.equal(v.hasPartial, false);
  assert.equal(v.openQty, 0.04);
  assert.equal(v.banked, null);
  assert.equal(v.total, null);
  assert.equal(closedLine(v), null);
  close(v.unrealised, 0.04 * (566 - 562.06));
  close(v.ifStopped, 0.04 * (563.3 - 562.06));
  assert.equal(partialView({ ...old, remaining_quantity: null, closed_quantity: null, banked_pnl: null }, 566).hasPartial, false);
});

test("a null price gives null unrealised and total, never NaN", () => {
  const v = partialView(live, null);
  assert.equal(v.unrealised, null);
  assert.equal(v.total, null);
  close(v.ifStopped, 0.0971 + 0.03 * 1.24);
});

test("positionView and the Positions page row use the open part and include the banked part in the stop result", () => {
  close(positionView({ ...live, current_price: 566 }).pnlIfStopped, 0.0971 + 0.03 * 1.24);
  close(positionView({ side: "long", entry_price: 562.06, stop_loss_price: 563.3, quantity: 0.04, current_price: 566 }).pnlIfStopped, 0.04 * 1.24);
  const row = openPositionView({ id: "x", ...live, initial_stop_price: 555 }, 566);
  close(row.unrealised, 0.03 * 3.94);
  const card = toCardPosition({ id: "x", ...live, initial_stop_price: 555 }, 566);
  assert.equal(card.remaining_quantity, 0.03);
  assert.equal(card.banked_pnl, live.banked_pnl);
  const plain = toCardPosition({ id: "y", side: "long", entry_price: 100, stop_loss_price: 95, initial_stop_price: 95, quantity: 2 }, 110);
  assert.equal(plain.unrealized_pnl, 20);
  assert.equal(plain.banked_pnl, null);
});

test("a paper trade: quantity is already the open part, original_quantity says what it opened with", () => {
  const paper = { side: "long", entry_price: 100, stop_loss_price: 95, quantity: 3, original_quantity: 4, remaining_quantity: 3, closed_quantity: 1, banked_pnl: 10 };
  const v = partialView(paper, 105);
  assert.equal(v.openQty, 3);
  assert.equal(v.originalQty, 4);
  assert.equal(closedLine(v), "Original 4, closed so far 1");
  close(v.unrealised, 15);
  close(v.total, 25);
  close(v.ifStopped, 10 + 3 * -5);
});
