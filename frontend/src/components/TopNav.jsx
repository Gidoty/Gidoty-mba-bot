import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { DESKTOP_TABS, HOME_ROUTE, desktopActive, desktopSplit, visibleTabCount } from "../lib/navigation.js";
import { navigate } from "../useHashRoute.js";
import BrandLogo from "./BrandLogo.jsx";
import NavIcon from "./navIcons.jsx";

// 15 px text, 64 px bar. Padding is 12 px a side from 768 px and 16 px from 1024 px, so the seven tabs keep as much room as possible at the narrow end. A keyboard focus shows a 2 px ring inside the tab (the list clips anything outside it).
const TAB_BASE = "group relative flex h-16 items-center whitespace-nowrap px-3 text-[15px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand-line lg:px-4";
// The bar under the active tab, and the lighter one that shows under a tab on hover. Both sit in the tab's padding, so they are as wide as the label.
const ACTIVE_BAR = "absolute inset-x-3 bottom-0 h-[3px] rounded-t-full bg-brand-line lg:inset-x-4";
const MORE_EXTRA = "gap-1.5";
const HOVER_BAR = "absolute inset-x-3 bottom-0 h-[3px] rounded-t-full bg-line-strong opacity-0 transition-opacity group-hover:opacity-60 lg:inset-x-4";

// The top navigation bar from 768 px: the logo, then the tabs in ONE row with the More button as the last item of that row, directly after the last visible tab. The tabs never wrap and never scroll sideways: the ones that do not
// fit move into the More menu, rightmost first. The room for tabs is the width of the slot after the logo MINUS the More button, so More is never clipped. Every width (each tab and the More button) is measured from a hidden
// copy that uses the same classes, so the split follows the real text and font. The slot stretches only to be measured; the tabs and More stay together at its left.
export default function TopNav({ route, onLogout, showAdmin = false }) {
  const [visible, setVisible] = useState(DESKTOP_TABS.length);
  const slotRef = useRef(null);
  const measureRef = useRef(null);

  useLayoutEffect(() => {
    const measure = () => {
      const slot = slotRef.current;
      const copy = measureRef.current;
      if (!slot || !copy) return;
      const widths = [...copy.children].map((c) => c.getBoundingClientRect().width);
      const moreWidth = widths.pop(); // the last child of the copy is the More button
      setVisible(visibleTabCount(widths, slot.clientWidth - moreWidth));
    };
    measure();
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null;
    if (observer && slotRef.current) observer.observe(slotRef.current);
    window.addEventListener("resize", measure);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(measure);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", measure);
    };
  }, []);

  const { tabs, overflow, menu } = desktopSplit(visible, showAdmin);
  const active = desktopActive(route, visible, showAdmin);

  return (
    <header className="sticky top-0 z-40 hidden border-b border-line bg-surface shell:block">
      <div className="mx-auto flex h-16 max-w-[1280px] items-center gap-4 px-4 lg:gap-6 lg:px-6">
        <button type="button" onClick={() => navigate(HOME_ROUTE)} className="shrink-0 text-left" aria-label="Metabridge Bot, Home">
          <BrandLogo dark={false} />
        </button>
        <nav ref={slotRef} aria-label="Main" className="flex h-16 min-w-0 flex-1 items-center justify-start">
          <ul className="flex h-16 shrink-0 flex-nowrap overflow-hidden">
            {tabs.map((t) => (
              <li key={t.route} className="shrink-0">
                <a href={`#/${t.route}`} aria-current={active === t.route ? "page" : undefined} className={`${TAB_BASE} ${active === t.route ? "text-brand-text" : "text-muted hover:text-fg"}`}>
                  {t.label}
                  <span aria-hidden="true" className={active === t.route ? ACTIVE_BAR : HOVER_BAR} />
                </a>
              </li>
            ))}
          </ul>
          <MoreMenu overflow={overflow} items={menu} route={route} active={active === "more"} onLogout={onLogout} />
        </nav>
      </div>
      <div ref={measureRef} aria-hidden="true" className="pointer-events-none invisible absolute left-0 top-0 flex whitespace-nowrap" style={{ height: 0, overflow: "hidden" }}>
        {DESKTOP_TABS.map((t) => (
          <span key={t.route} className={TAB_BASE}>
            {t.label}
          </span>
        ))}
        <span className={`${TAB_BASE} ${MORE_EXTRA}`}>
          <MoreLabel open={false} />
        </span>
      </div>
    </header>
  );
}

// The More menu: the tabs that did not fit, then Notifications, Testnet / Practice, Help & Guide, Account (and Admin for an admin), then Log out. Keyboard: Enter, Space or the down arrow opens it and focuses the first entry;
// the arrows, Home and End move between entries; Escape closes it and gives the focus back to the More button; Tab and a click outside close it.
function MoreMenu({ overflow, items, route, active, onLogout }) {
  const [open, setOpen] = useState(false);
  const buttonRef = useRef(null);
  const menuRef = useRef(null);
  const entries = () => [...(menuRef.current?.querySelectorAll('[role="menuitem"]') || [])];

  const close = useCallback((returnFocus) => {
    setOpen(false);
    if (returnFocus) buttonRef.current?.focus();
  }, []);

  useEffect(() => {
    if (!open) return undefined;
    entries()[0]?.focus();
    const outside = (e) => {
      if (!menuRef.current?.contains(e.target) && !buttonRef.current?.contains(e.target)) close(false);
    };
    document.addEventListener("mousedown", outside);
    return () => document.removeEventListener("mousedown", outside);
  }, [open, close]);

  function onButtonKey(e) {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setOpen(true);
    }
  }

  function onMenuKey(e) {
    const list = entries();
    const i = list.indexOf(document.activeElement);
    if (e.key === "Escape") {
      e.preventDefault();
      close(true);
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      list[(i + 1) % list.length]?.focus();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      list[(i - 1 + list.length) % list.length]?.focus();
    } else if (e.key === "Home") {
      e.preventDefault();
      list[0]?.focus();
    } else if (e.key === "End") {
      e.preventDefault();
      list[list.length - 1]?.focus();
    } else if (e.key === "Tab") {
      close(false);
    }
  }

  const item = "flex h-12 w-full items-center gap-3 px-4 text-left text-[15px] font-normal focus:outline-none focus-visible:bg-surface-2 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand-line";
  const entry = (t) => (
    <a key={t.route} role="menuitem" tabIndex={-1} href={`#/${t.route}`} aria-current={route === t.route ? "page" : undefined} onClick={() => close(false)} className={`${item} ${route === t.route ? "text-brand-text" : "text-fg"} hover:bg-surface-2`}>
      <NavIcon route={t.route} className={`h-5 w-5 ${route === t.route ? "text-brand-text" : "text-muted"}`} />
      {t.label}
    </a>
  );

  return (
    <div className="relative shrink-0">
      <button
        ref={buttonRef}
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls="top-more-menu"
        onClick={() => setOpen((v) => !v)}
        onKeyDown={onButtonKey}
        className={`${TAB_BASE} ${MORE_EXTRA} ${active ? "text-brand-text" : "text-muted hover:text-fg"}`}
      >
        <MoreLabel open={open} />
        <span aria-hidden="true" className={active ? ACTIVE_BAR : HOVER_BAR} />
      </button>
      {open && (
        <div ref={menuRef} id="top-more-menu" role="menu" aria-label="More" onKeyDown={onMenuKey} className="absolute right-0 top-full z-50 mt-1 w-72 overflow-hidden rounded-card border border-line bg-surface py-1.5 shadow-lg">
          {overflow.map(entry)}
          {overflow.length > 0 && <div role="separator" className="mx-4 my-1.5 border-t border-line" />}
          {items.map(entry)}
          <div role="separator" className="mx-4 my-1.5 border-t border-line" />
          <button type="button" role="menuitem" tabIndex={-1} onClick={() => { close(false); onLogout(); }} className={`${item} text-fg hover:bg-surface-2`}>
            <NavIcon route="logout" className="h-5 w-5 text-muted" />
            Log out
          </button>
        </div>
      )}
    </div>
  );
}

// The words "More" and the chevron: shared by the real button and the hidden measuring copy, so both are the same width.
function MoreLabel({ open }) {
  return (
    <>
      More
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" className={`h-4 w-4 transition-transform ${open ? "rotate-180" : ""}`}>
        <path d="M6 9l6 6 6-6" />
      </svg>
    </>
  );
}
