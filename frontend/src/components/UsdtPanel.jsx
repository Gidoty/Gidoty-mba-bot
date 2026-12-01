import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError, api } from "../api/client.js";
import { useAccount } from "../context/AccountContext.jsx";
import { HOME_ROUTE } from "../lib/navigation.js";
import { CHECK_COOLDOWN_SECONDS, GO_TO_BOT_LABEL, NEW_INVOICE_LABEL, POLL_SECONDS, SENT_LABEL, SUPPORT_LABEL, checkErrorMessage, checkMessage, clockOffsetMs, panelView, shouldResume, startRedirect, supportUrl } from "../lib/usdtPanel.js";
import { navigate } from "../useHashRoute.js";
import { primaryButton, secondaryButton } from "./form.jsx";

// Reads the state of the customer's latest USDT invoice from OUR database (GET /api/billing/crypto/status: no call to the payment provider) now and then every POLL_SECONDS while `enabled`.
export function useCryptoStatus(enabled) {
  const [state, setState] = useState({ status: null, offset: 0, failed: false });
  const alive = useRef(true);
  const load = useCallback(async () => {
    try {
      const status = await api.get("/billing/crypto/status");
      if (alive.current) setState({ status, offset: clockOffsetMs(status.server_time, Date.now()), failed: false });
    } catch {
      if (alive.current) setState((s) => ({ ...s, failed: true }));
    }
  }, []);
  useEffect(() => {
    alive.current = true;
    if (!enabled) return undefined;
    load();
    const id = setInterval(load, POLL_SECONDS * 1000);
    return () => {
      alive.current = false;
      clearInterval(id);
    };
  }, [enabled, load]);
  return { ...state, reload: load };
}

// The panel for one USDT payment: the stages the payment provider reported, a bold box saying exactly what to pay, and a new invoice when the provider says the old one expired. No countdown of our own: the provider's payment page has one.
export default function UsdtPanel({ invoiceUrl, onNewInvoice, newInvoiceBusy = false, newInvoiceError = null }) {
  const { status, failed, reload } = useCryptoStatus(true);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null);
  const [error, setError] = useState(null);
  const [cooldownUntil, setCooldownUntil] = useState(0);
  const [tick, setTick] = useState(Date.now());
  const { onCustomerChanged, reloadAccount } = useAccount();
  const view = panelView(status);
  const confirmed = Boolean(view?.showGoToBot);
  const cancelMove = useRef(null);
  const moving = useRef(false);

  // A confirmed payment: refresh the subscription state the app uses, then open the bot (Home, where the customer links Binance). By itself after REDIRECT_SECONDS, or at once on the button; the timer is
  // cleared when the customer presses the button first and when the panel goes away.
  async function goToBot() {
    if (moving.current) return;
    moving.current = true;
    if (cancelMove.current) cancelMove.current();
    await Promise.allSettled([onCustomerChanged ? onCustomerChanged() : null, reloadAccount()]);
    navigate(HOME_ROUTE);
  }
  useEffect(() => {
    if (!confirmed) return undefined;
    cancelMove.current = startRedirect(goToBot);
    return () => {
      if (cancelMove.current) cancelMove.current();
    };
  }, [confirmed]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (cooldownUntil <= tick) return undefined;
    const id = setTimeout(() => setTick(Date.now()), 1000); // one step per second while the button waits
    return () => clearTimeout(id);
  }, [cooldownUntil, tick]);
  useEffect(() => {
    reload(); // a new invoice was just created: read it now instead of waiting for the next poll
  }, [invoiceUrl, reload]);

  if (!view) {
    return (
      <div className="rounded-ctl border border-line bg-surface p-4" role="status">
        <p className="text-sm text-muted">{failed ? "We could not read your payment status. Retrying..." : "Loading your payment status..."}</p>
      </div>
    );
  }
  const waitingSeconds = Math.max(0, Math.ceil((cooldownUntil - tick) / 1000));

  async function sent() {
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const answer = await api.post("/billing/crypto/check", { reference: view.reference });
      setMessage(checkMessage(answer, status?.invoice));
      setCooldownUntil(Date.now() + CHECK_COOLDOWN_SECONDS * 1000);
      setTick(Date.now());
      reload();
    } catch (err) {
      setError(checkErrorMessage(err instanceof ApiError ? err.status : 0, err instanceof ApiError && err.status >= 500 ? err.message : null));
      if (err instanceof ApiError && err.status === 429) {
        setCooldownUntil(Date.now() + CHECK_COOLDOWN_SECONDS * 1000);
        setTick(Date.now());
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-label="USDT payment" className="rounded-ctl border border-line bg-surface p-4">
      <h3 className="text-sm font-semibold text-fg">{view.headline}</h3>
      {view.detail && <p className="mt-1 text-sm text-muted">{view.detail}</p>}
      {view.hint && <p className="mt-1 text-sm text-muted">{view.hint}</p>}
      {view.showReference && (
        <p className="mt-2 text-sm text-fg">
          Reference for support: <span className="select-all break-all font-mono">{view.reference}</span>
        </p>
      )}
      {view.assetBox && (
        <div role="note" aria-label="What to pay" className="mt-3 rounded-ctl border-2 border-warn bg-warn-soft p-4 text-fg">
          <p className="text-xl font-bold leading-snug">{view.assetBox.heading}</p>
          {view.assetBox.amount && <p className="mt-1 text-base font-semibold">{view.assetBox.amount}</p>}
          <p className="mt-2 text-sm">{view.assetBox.warning}</p>
        </div>
      )}
      {!view.terminal && invoiceUrl && (view.stage === "waiting" || view.stage === "underpaid") && (
        <p className="mt-3">
          <a href={invoiceUrl} target="_blank" rel="noopener noreferrer" className={`${secondaryButton} w-full sm:w-auto`}>
            Open the payment page
          </a>
        </p>
      )}
      <div className="mt-3 flex flex-wrap items-center gap-3">
        {view.showSent && (
          <button type="button" onClick={sent} disabled={busy || waitingSeconds > 0} className={`${primaryButton} w-full sm:w-auto`}>
            {busy ? "Checking..." : waitingSeconds > 0 ? `${SENT_LABEL} (wait ${waitingSeconds}s)` : SENT_LABEL}
          </button>
        )}
        {view.showGoToBot && (
          <button type="button" onClick={goToBot} className={`${primaryButton} w-full sm:w-auto`}>
            {GO_TO_BOT_LABEL}
          </button>
        )}
        {view.showSupport && (
          <a href={supportUrl(view.reference)} target="_blank" rel="noopener noreferrer" className={`${primaryButton} w-full sm:w-auto`}>
            {SUPPORT_LABEL}
          </a>
        )}
        {view.showNewInvoice && (
          <button type="button" onClick={onNewInvoice} disabled={newInvoiceBusy} className={`${view.showSent ? secondaryButton : primaryButton} w-full sm:w-auto`}>
            {newInvoiceBusy ? "Creating..." : NEW_INVOICE_LABEL}
          </button>
        )}
      </div>
      {view.newInvoiceNote && <p className="mt-2 text-xs text-muted">{view.newInvoiceNote}</p>}
      <div aria-live="polite" className="mt-2">
        {message && <p className="text-sm text-fg">{message}</p>}
        {(error || newInvoiceError) && (
          <p role="alert" className="text-sm text-neg">
            {error || newInvoiceError}
          </p>
        )}
      </div>
      {failed && <p className="mt-2 text-xs text-muted">We could not refresh the status just now. We will keep trying.</p>}
    </section>
  );
}

// Whether to open the panel by itself when the page loads: the customer reloaded in the middle of a payment.
export function useResumeUsdt(enabled) {
  const [resume, setResume] = useState(false);
  useEffect(() => {
    if (!enabled) return undefined;
    let live = true;
    api.get("/billing/crypto/status").then(
      (status) => live && setResume(shouldResume(status, Date.now(), clockOffsetMs(status.server_time, Date.now()))),
      () => {}
    );
    return () => {
      live = false;
    };
  }, [enabled]);
  return resume;
}
