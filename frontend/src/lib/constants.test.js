import assert from "node:assert/strict";
import test from "node:test";

import { closeReasonLabel } from "../constants.js";

test("both take-profit close reasons read Take-profit", () => {
  assert.equal(closeReasonLabel("take_profit_market"), "Take-profit");
  assert.equal(closeReasonLabel("take_profit_immediate"), "Take-profit");
});

test("a stop that fired at Binance keeps its label", () => {
  assert.equal(closeReasonLabel("exchange_stop_triggered"), "Stop-loss (at Binance)");
});

test("an unknown or missing reason still reads Signal exit", () => {
  assert.equal(closeReasonLabel("something_new"), "Signal exit");
  assert.equal(closeReasonLabel(null), "Signal exit");
  assert.equal(closeReasonLabel(undefined), "Signal exit");
});
