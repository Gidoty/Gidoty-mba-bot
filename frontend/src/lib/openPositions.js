// What the Positions page shows for every open trade, from GET /api/account/positions (the trades) and GET /api/account/positions/prices (the latest public price of each pair). Pure, so it can be tested.
// Nothing about the account itself appears here: only the trade's own price move, its result in the quote currency and its result in R.
import { fmt, signed } from "./format.js";
import { partialView } from "./partialClose.js";

export const LABELS = {
  pair: "Pair",
  entry: "Entry price",
  current: "Current price",
  stop: "Stop",
  unrealised: "Unrealised result",
  priceMove: "Price move since entry",
  r: "Result in R",
};
// Said once under the two figures, so nobody reads the percent as the return on an account.
export const PRICE_MOVE_NOTE = "Price move is the change in the price of the pair since your entry. It is not a return on your account.";
export const R_NOTE = "1 R is the distance from your entry to the stop the trade started with.";
export const PRICE_POLL_SECONDS = 15;

const num = (x) => (typeof x === "number" && Number.isFinite(x) ? x : null);

// trade: an item of GET /account/positions; price: the pair's latest price or null/undefined.
export function openPositionView(trade, price) {
  const long = String(trade.side).toLowerCase() === "long";
  const entry = num(trade.entry_price);
  const now = num(price) !== null && price > 0 ? price : null;
  const qty = num(trade.quantity);
  const initial = num(trade.initial_stop_price);
  const move = entry !== null && now !== null ? (long ? now - entry : entry - now) : null; // positive when the price moved in the trade's favour
  const risk = entry !== null && initial !== null ? Math.abs(entry - initial) : null;
  return {
    id: trade.id,
    pair: trade.pair || null,
    long,
    side: long ? "long" : "short",
    entry,
    current: now,
    stop: num(trade.stop_loss_price),
    quantity: qty,
    unrealised: move !== null && qty !== null ? move * (partialView(trade, now).openQty ?? qty) : null, // the open part only when some of the trade has closed
    priceMovePct: move !== null && entry ? (move / entry) * 100 : null,
    r: move !== null && risk ? move / risk : null,
  };
}

// "+1.23%", "-0.40%", "0.00%" (a zero has no sign); "-" when unknown.
export function formatPriceMove(pct) {
  if (pct === null || pct === undefined || Number.isNaN(pct)) return "-";
  const s = signed(pct, 2);
  return s === "-" ? s : `${s}%`;
}

// "+0.45 R", "-1.00 R"; "-" when unknown.
export function formatR(r) {
  if (r === null || r === undefined || Number.isNaN(r)) return "-";
  const s = signed(r, 2);
  return s === "-" ? s : `${s} R`;
}

// The card's position shape (components/dashboard/PositionCard.jsx reads these fields).
export function toCardPosition(trade, price) {
  const v = openPositionView(trade, price);
  return {
    pair: v.pair,
    side: trade.side,
    entry_price: v.entry,
    current_price: v.current,
    stop_loss_price: v.stop,
    quantity: v.quantity,
    original_quantity: trade.original_quantity ?? null,
    remaining_quantity: trade.remaining_quantity ?? null,
    closed_quantity: trade.closed_quantity ?? null,
    banked_pnl: trade.banked_pnl ?? null,
    unrealized_pnl: v.unrealised,
    opened_at: trade.opened_at,
    protected: trade.protected ?? null,
    price_move_pct: v.priceMovePct,
    r_result: v.r,
  };
}

export const _fmt = fmt; // re-exported only so the test can check the same formatter the card uses
