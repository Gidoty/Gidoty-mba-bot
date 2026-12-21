import NavIcon from "../components/navIcons.jsx";
import { moreGroups } from "../lib/navigation.js";

// More: every page that has no tab in the bottom bar, in groups: flat rows on the page background (16 px text, a muted chevron), a small muted heading over each group and a hairline between groups. A page of its own (not a pop-up), so the list starts at the top of the screen. Log out is inside Account.
export default function More({ showAdmin = false }) {
  return (
    <div className="mx-auto -mx-4 max-w-3xl shell:mx-auto">
      {moreGroups(showAdmin).map((group) => (
        <section key={group.title} aria-label={group.title} className="border-t border-line first:border-t-0">
          <h2 className="px-4 pb-2 pt-6 text-sm font-medium text-muted">{group.title}</h2>
          <ul>
            {group.items.map((item) => (
              <li key={item.route}>
                <a href={`#/${item.route}`} className="flex min-h-[56px] items-center gap-3 px-4 text-base font-normal text-fg hover:bg-surface-2 active:bg-surface-2">
                  <NavIcon route={item.route} className="h-[22px] w-[22px] text-muted" />
                  <span className="min-w-0 flex-1">{item.label}</span>
                  <NavIcon route="chevron" className="h-5 w-5 text-muted" />
                </a>
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
