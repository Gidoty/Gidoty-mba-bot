// The numbers of an open trade that has already closed part of itself at a take-profit level, in one pure function so the Home and Positions pages share them and they can be tested.
// DISPLAY ONLY. `trade` is the API shape (GET /account/position, /account/positions, /trades): side, entry_price, stop_loss_price, quantity (the original size for live and demo trades, the open part for paper trades) and, when part has closed,
// original_quantity, remaining_quantity, closed_quantity, banked_pnl (original_quantity is what the trade opened with: a paper trade's `quantity` already has the closed parts taken off). An older API, or a trade with nothing closed, has none of the three: every figure then falls back to today's value (the whole quantity is open).
// Money is before fees. Nothing here is rounded.

const finite = (x) => typeof x === "number" && Number.isFinite(x);

export function partialView(trade, price) {
  const dir = String(trade.side).toLowerCase() === "long" ? 1 : -1;
  const entry = finite(trade.entry_price) ? trade.entry_price : null;
  const stop = finite(trade.stop_loss_price) ? trade.stop_loss_price : null;
  const original = finite(trade.original_quantity) ? trade.original_quantity : finite(trade.quantity) ? trade.quantity : null;
  const now = finite(price) && price > 0 ? price : null;

  const hasPartial = finite(trade.remaining_quantity) && finite(trade.closed_quantity) && trade.closed_quantity > 0 && finite(trade.banked_pnl);
  const openQty = hasPartial ? Math.max(trade.remaining_quantity, 0) : original;
  const closedQty = hasPartial ? trade.closed_quantity : null;
  const banked = hasPartial ? trade.banked_pnl : null;

  const unrealised = entry !== null && now !== null && openQty !== null ? openQty * (now - entry) * dir : null;
  const total = hasPartial && unrealised !== null ? banked + unrealised : null;
  const rest = entry !== null && stop !== null && openQty !== null ? openQty * (stop - entry) * dir : null;
  const ifStopped = rest === null ? null : hasPartial ? banked + rest : rest;
  return { hasPartial, originalQty: original, openQty, closedQty, banked, unrealised, total, ifStopped };
}

// "Original 0.04, closed so far 0.01"; null when nothing has closed.
export function closedLine(view) {
  if (!view.hasPartial || view.originalQty === null) return null;
  return `Original ${view.originalQty}, closed so far ${view.closedQty}`;
}
