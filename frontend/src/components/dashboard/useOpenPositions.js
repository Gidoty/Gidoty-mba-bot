import { useCallback, useEffect, useState } from "react";

import { api } from "../../api/client.js";
import { PRICE_POLL_SECONDS } from "../../lib/openPositions.js";

// Every open trade of the account (GET /account/positions, our own database) and the latest public price of each pair (GET /account/positions/prices), the prices refreshed every PRICE_POLL_SECONDS.
// status: "loading" | "error" | "ready". A price that could not be read is null; the trade is still shown.
export default function useOpenPositions(accountId) {
  const [state, setState] = useState({ status: "loading", trades: [], prices: {} });
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setState({ status: "loading", trades: [], prices: {} });
    api
      .get("/account/positions")
      .then((body) => !cancelled && setState({ status: "ready", trades: body.trades || [], prices: {} }))
      .catch(() => !cancelled && setState({ status: "error", trades: [], prices: {} }));
    return () => {
      cancelled = true;
    };
  }, [accountId, tick]);

  useEffect(() => {
    if (state.status !== "ready" || state.trades.length === 0) return undefined;
    let cancelled = false;
    const load = () =>
      api
        .get("/account/positions/prices")
        .then((body) => !cancelled && setState((s) => ({ ...s, prices: body.prices || {} })))
        .catch(() => {});
    load();
    const id = setInterval(load, PRICE_POLL_SECONDS * 1000);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [state.status, state.trades.length]);

  const reload = useCallback(() => setTick((n) => n + 1), []);
  return { ...state, reload };
}
