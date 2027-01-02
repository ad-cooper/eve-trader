import { html } from '../lib.js';
import { fmtISK } from '../utils.js';

const DESK_ORDER = ['hold', 'tactical', 'evergreen'];

const PARAM_GROUPS = [
  {
    id: 'line_capital',
    title: 'Line Capital Bounds (Per-Item ISK)',
    params: 'min_line_cap (floor) · max_line_cap (ceiling)',
    summary:
      'How much ISK one item (one "line") is allowed to take. min_line_cap skips tiny lines; max_line_cap stops one item from hogging the desk.',
    example:
      'Example: if max_line_cap is 1.50B ISK, a 4B ISK item is capped at 1.50B ISK even if the desk has cash left.',
  },
  {
    id: 'liquidity_flow',
    title: 'Market Depth & V3 Risk Scaling',
    params: 'vol_pct · v3.capturable_* · v3.risk_cv_14d_*',
    summary:
      'Sizes lines from recent volume, bid share, and 14d volatility rather than static profile turnover/spread floors.',
    example:
      'Example: 22% vol_pct on a 100-unit/day item caps baseline turnover scaling before V3 risk haircuts.',
  },
  {
    id: 'margin_gate',
    title: 'Entry Margin Gate',
    params: 'min_margin · v3.margin_gate_factor · v3.realized_profit_factor',
    summary:
      'Applies V3 haircut/profit factors during sizing and checks expected net margin against the desk min_margin floor.',
    example:
      'Example: 18% min_margin with 0.92× margin_gate_factor discounts optimistic paper margins before entry.',
  },
  {
    id: 'hold_180d',
    title: 'Hold Discount & Exit Anchor (180d)',
    params: 'max_vwap_ratio_180d · sell_vwap180_mult · v3.hold_buy_p20_ratio',
    summary:
      'Checks whether a Hold item is discounted vs. its 180d VWAP and sets the 180d exit/entry anchors.',
    example:
      'Example: max_vwap_ratio_180d ≤ 0.90 keeps Hold scoped to discounted FARMED_RNG / LP_FACTION lines.',
  },
  {
    id: 'swing_30d',
    title: 'Short-Term Pricing & Guards',
    params: 'sell_vwap30_mult · v3.p20_min_ratio · v3.buy_discount_ratio',
    summary:
      'Sets 30d exit multipliers and V3 buy floors/discounts for Tactical and Evergreen without legacy profile spread/dump gates.',
    example:
      'Example: p20_min_ratio floors Tactical bids against recent lows before applying buy_discount_ratio.',
  },
  {
    id: 'supply_routing',
    title: 'Supply-Class Desk Routing',
    params: 'supply_class · excluded_categories · ratio',
    summary:
      'Separates desks by supply archetype—MANUFACTURED for Evergreen, LP_FACTION / FARMED_RNG for Tactical, and discounted FARMED_RNG / LP_FACTION for Hold.',
    example:
      'Example: unspent upstream budget cascades HOLD → TACTICAL → EVERGREEN.',
  },
];

const TOOLTIPS = {
  waterfall:
    'Desks fill in order HOLD → TACTICAL → EVERGREEN. Any cash a desk cannot spend rolls down to the next desk.',
  margin_gate_factor:
    'Global V3 multiplier applied to margin checks before comparing against a desk min_margin floor.',
  realized_profit_factor:
    'Global V3 scaling factor applied to realized profit estimates in sizing/scoring.',
  primary_separator:
    'The main rule (or live rejection count when provided) that separates this desk from the others.',
  max_vwap_ratio_180d: `${PARAM_GROUPS[3].summary} ${PARAM_GROUPS[3].example}`,
  tactical_archetype:
    'Tactical candidate selection focuses on LP_FACTION and FARMED_RNG supply classes with V3 loss/swing guards.',
  evergreen_archetype:
    'Evergreen candidate selection focuses on MANUFACTURED supply with V3 CV and ask-overshoot controls.',
  margin_floor: `${PARAM_GROUPS[2].summary} ${PARAM_GROUPS[2].example}`,
  line_cap_vol: `${PARAM_GROUPS[0].summary} ${PARAM_GROUPS[0].example} Also shows vol_pct.`,
  pricing_anchors:
    'Reference multipliers used to set buy caps or sell targets relative to historical VWAP or V3 ratios.',
  v3_cv_fade:
    'Evergreen V3 stability & ask guards: 14d CV threshold and max ask overshoot ratio.',
  v3_p20_disc:
    'Tactical V3 anchors: p20 floor ratio, normal buy discount, and dump buy discount.',
  v3_dip_ask:
    'Hold V3 entry ratio against p20 / VWAP anchor.',
};

const pct = (v, d = 1) =>
  v === null || v === undefined || Number.isNaN(Number(v)) ? '—' : `${Number(v).toFixed(d)}%`;

const num = (v, d = 2) =>
  v === null || v === undefined || Number.isNaN(Number(v)) ? '—' : Number(v).toFixed(d);

function Tip({ text, children, align = 'left' }) {
  if (!text) return children;
  const alignClass =
    align === 'right'
      ? 'right-0'
      : align === 'center'
        ? 'left-1/2 -translate-x-1/2'
        : 'left-0';

  return html`
    <span class="relative inline-flex items-center group cursor-help" title=${text}>
      ${children}
      <span
        class=${`pointer-events-none opacity-0 group-hover:opacity-100 transition-opacity duration-150
                 invisible group-hover:visible z-30 absolute top-full mt-1.5 w-80 ${alignClass}
                 rounded-md bg-slate-950 border border-slate-700 px-3 py-2 text-[11px] font-sans
                 leading-relaxed text-slate-200 shadow-xl whitespace-normal`}
      >
        ${text}
      </span>
    </span>
  `;
}

function renderSeparatorBadge(label, accentClass, tooltipText) {
  return html`
    <${Tip} text=${tooltipText}>
      <span class="inline-flex items-center gap-1 text-[10px] font-mono uppercase tracking-wider px-2 py-0.5 rounded border ${accentClass}">
        <span>★ Primary Gate</span>
        <span class="text-white/90 font-semibold">${label}</span>
      </span>
    <//>
  `;
}

function renderMissingProfiles() {
  return html`
    <div class="bg-eveCard border border-eveBorder rounded-lg p-6 text-xs font-mono text-slate-400">
      Live <span class="text-white">desk_profiles</span> not yet provided to <span class="text-white">GuideTab</span>.
      Pass <span class="text-eveCyan">state.desk_profiles</span> from the dashboard state payload (no fallback profiles are bundled).
    </div>
  `;
}

export function GuideTab({ deskMetrics, deskProfiles, v3Globals, gateSeparators }) {
  const hasAllProfiles =
    deskProfiles && DESK_ORDER.every((k) => deskProfiles[k] && typeof deskProfiles[k] === 'object');

  if (!hasAllProfiles) {
    return renderMissingProfiles();
  }

  const hld = deskProfiles.hold;
  const tac = deskProfiles.tactical;
  const eg = deskProfiles.evergreen;

  const hldPricing = hld.pricing ?? {};
  const tacPricing = tac.pricing ?? {};
  const egPricing = eg.pricing ?? {};

  const hldV3 = hld.v3 ?? {};
  const tacV3 = tac.v3 ?? {};
  const egV3 = eg.v3 ?? {};

  const allocLabel = (key, profile) => {
    const cap = deskMetrics?.[key]?.cap;
    if (cap !== undefined && cap !== null) return `${fmtISK(cap)} Allocated`;
    if (profile.ratio !== undefined && profile.ratio !== null) {
      return `${pct(profile.ratio * 100, 0)} Ratio`;
    }
    return '—';
  };

  const primaryGate = (key, fallbackText) => {
    const sep = gateSeparators?.[key];
    if (sep?.label) {
      const countTxt = sep.rejected_count != null ? ` (${sep.rejected_count} cut)` : '';
      return `${sep.label}${countTxt}`;
    }
    return fallbackText;
  };

  const marginHaircut = v3Globals?.margin_gate_factor;
  const profitFactor = v3Globals?.realized_profit_factor;

  return html`
    <div class="space-y-6">
      <div class="bg-eveCard border border-eveBorder rounded-lg p-5 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 class="text-base font-bold text-white">Live Desk Gate Hierarchy</h2>
            <${Tip} text=${TOOLTIPS.waterfall}>
              <p class="text-xs text-slate-400">
                Waterfall order is <span class="font-mono text-eveAmber">HOLD → TACTICAL → EVERGREEN</span>; unspent upstream budget cascades downstream.
              </p>
            <//>
          </div>
          <div class="flex flex-wrap gap-2 text-[11px] font-mono">
            <${Tip} text=${TOOLTIPS.margin_gate_factor} align="right">
              <span class="px-2.5 py-1 rounded bg-slate-900 border border-slate-700 text-slate-300">
                Margin Gate Factor: <strong class="text-white">${marginHaircut != null ? `${num(marginHaircut, 2)}×` : '—'}</strong>
              </span>
            <//>
            <${Tip} text=${TOOLTIPS.realized_profit_factor} align="right">
              <span class="px-2.5 py-1 rounded bg-slate-900 border border-slate-700 text-slate-300">
                Realized Profit Factor: <strong class="text-white">${profitFactor != null ? `${num(profitFactor, 2)}×` : '—'}</strong>
              </span>
            <//>
          </div>
        </div>

        <div class="overflow-x-auto">
          <table class="w-full text-xs font-mono border-collapse">
            <thead>
              <tr class="border-b border-slate-800 text-slate-400 text-left">
                <th class="py-2 pr-3">Dimension</th>
                <th class="py-2 px-3 text-eveAmber">Hold (Desk 3)</th>
                <th class="py-2 px-3 text-purple-400">Tactical (Desk 2)</th>
                <th class="py-2 pl-3 text-eveCyan">Evergreen (Desk 1)</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-800/70 text-slate-200">
              <tr>
                <td class="py-2 pr-3 text-slate-400">
                  <${Tip} text=${TOOLTIPS.primary_separator}><span>Primary Separator</span><//>
                </td>
                <td class="py-2 px-3 bg-amber-950/20">
                  <${Tip} text=${TOOLTIPS.max_vwap_ratio_180d}>
                    <strong class="text-eveAmber">${primaryGate('hold', `max_vwap_ratio_180d ≤ ${num(hld.max_vwap_ratio_180d, 2)}`)}</strong>
                  <//>
                </td>
                <td class="py-2 px-3 bg-purple-950/20">
                  <${Tip} text=${TOOLTIPS.tactical_archetype}>
                    <strong class="text-purple-300">${primaryGate('tactical', 'LP_FACTION / FARMED_RNG')}</strong>
                  <//>
                </td>
                <td class="py-2 pl-3 bg-cyan-950/20">
                  <${Tip} text=${TOOLTIPS.evergreen_archetype}>
                    <strong class="text-eveCyan">${primaryGate('evergreen', 'MANUFACTURED')}</strong>
                  <//>
                </td>
              </tr>
              <tr>
                <td class="py-2 pr-3 text-slate-400">
                  <${Tip} text=${TOOLTIPS.margin_floor}><span>Min Margin Floor</span><//>
                </td>
                <td class="py-2 px-3">min ${pct(hld.min_margin)}</td>
                <td class="py-2 px-3">min ${pct(tac.min_margin)}</td>
                <td class="py-2 pl-3">min ${pct(eg.min_margin)}</td>
              </tr>
              <tr>
                <td class="py-2 pr-3 text-slate-400">
                  <${Tip} text=${TOOLTIPS.line_cap_vol}><span>Line Cap & Vol Share</span><//>
                </td>
                <td class="py-2 px-3">${fmtISK(hld.min_line_cap)}–${fmtISK(hld.max_line_cap)} · ${pct((hld.vol_pct ?? 0) * 100, 0)}</td>
                <td class="py-2 px-3">${fmtISK(tac.min_line_cap)}–${fmtISK(tac.max_line_cap)} · ${pct((tac.vol_pct ?? 0) * 100, 0)}</td>
                <td class="py-2 pl-3">${fmtISK(eg.min_line_cap)}–${fmtISK(eg.max_line_cap)} · ${pct((eg.vol_pct ?? 0) * 100, 0)}</td>
              </tr>
              <tr>
                <td class="py-2 pr-3 text-slate-400">
                  <${Tip} text=${TOOLTIPS.pricing_anchors}><span>Pricing Anchors</span><//>
                </td>
                <td class="py-2 px-3">180d × ${num(hldPricing.sell_vwap180_mult, 2)} · p20×${num(hldV3.hold_buy_p20_ratio, 2)}</td>
                <td class="py-2 px-3">30d × ${num(tacPricing.sell_vwap30_mult, 3)} · p20≥${num(tacV3.p20_min_ratio, 2)}</td>
                <td class="py-2 pl-3">30d × ${num(egPricing.sell_vwap30_mult, 3)} · ask≤${num(egV3.evergreen_max_ask_overshoot, 2)}×</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="grid grid-cols-1 md:grid-cols-3 gap-6">
        <div class="bg-eveCard border border-eveBorder p-6 rounded-lg space-y-3">
          <div class="flex items-center justify-between gap-2">
            <span class="text-xs font-mono px-2 py-0.5 rounded bg-cyan-950 text-eveCyan border border-cyan-800 font-bold uppercase">Desk 1</span>
            <span class="text-sm font-mono font-bold text-white">${allocLabel('evergreen', eg)}</span>
          </div>
          <h3 class="text-lg font-bold text-white">Evergreen Desk (Core Turnover)</h3>
          <div class="flex flex-wrap gap-1.5">
            ${renderSeparatorBadge(
              primaryGate('evergreen', 'MANUFACTURED'),
              'bg-cyan-950/70 border-cyan-700 text-eveCyan',
              TOOLTIPS.evergreen_archetype
            )}
            ${renderSeparatorBadge(
              `Floor ${pct(eg.min_margin)}`,
              'bg-slate-900 border-slate-700 text-slate-200',
              TOOLTIPS.margin_floor
            )}
          </div>
          <div class="border-t border-slate-800 pt-3 space-y-1.5 text-xs font-mono">
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.margin_floor}><span>Min Margin:</span><//>
              <span class="text-eveCyan font-semibold">${pct(eg.min_margin)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.evergreen_archetype}><span>Supply / Price Band:</span><//>
              <span class="text-slate-200">MFG · ${num(eg.min_price_m, 0)}–${num(eg.max_price_m, 0)}M</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.line_cap_vol}><span>Line Bounds / Vol:</span><//>
              <span class="text-slate-200">
                ${fmtISK(eg.min_line_cap)}–${fmtISK(eg.max_line_cap)} · ≤${pct((eg.vol_pct ?? 0) * 100, 0)}
              </span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.pricing_anchors}><span>Sell×30d:</span><//>
              <span class="text-slate-200">×${num(egPricing.sell_vwap30_mult, 3)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.v3_cv_fade}><span>V3 CV / Fade:</span><//>
              <span class="text-slate-200">CV ${num(egV3.evergreen_cv_14d_threshold, 2)} · ask≤${num(egV3.evergreen_max_ask_overshoot, 2)}×</span>
            </div>
          </div>
        </div>

        <div class="bg-eveCard border border-eveBorder p-6 rounded-lg space-y-3">
          <div class="flex items-center justify-between gap-2">
            <span class="text-xs font-mono px-2 py-0.5 rounded bg-purple-950 text-purple-400 border border-purple-800 font-bold uppercase">Desk 2</span>
            <span class="text-sm font-mono font-bold text-white">${allocLabel('tactical', tac)}</span>
          </div>
          <h3 class="text-lg font-bold text-white">Tactical Desk (Asymmetric Alpha)</h3>
          <div class="flex flex-wrap gap-1.5">
            ${renderSeparatorBadge(
              primaryGate('tactical', 'LP / RNG'),
              'bg-purple-950/70 border-purple-700 text-purple-300',
              TOOLTIPS.tactical_archetype
            )}
            ${renderSeparatorBadge(
              `Floor ${pct(tac.min_margin)}`,
              'bg-slate-900 border-slate-700 text-slate-200',
              TOOLTIPS.margin_floor
            )}
          </div>
          <div class="border-t border-slate-800 pt-3 space-y-1.5 text-xs font-mono">
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.margin_floor}><span>Min Margin:</span><//>
              <span class="text-purple-400 font-semibold">${pct(tac.min_margin)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.tactical_archetype}><span>Supply / Price Band:</span><//>
              <span class="text-slate-200">LP/RNG · ${num(tac.min_price_m, 0)}–${num(tac.max_price_m, 0)}M</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.line_cap_vol}><span>Line Cap & Vol Share:</span><//>
              <span class="text-slate-200">${fmtISK(tac.min_line_cap)}–${fmtISK(tac.max_line_cap)} · ≤${pct((tac.vol_pct ?? 0) * 100, 0)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.pricing_anchors}><span>Sell×30d:</span><//>
              <span class="text-slate-200">×${num(tacPricing.sell_vwap30_mult, 3)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.v3_p20_disc}><span>V3 p20 / Disc:</span><//>
              <span class="text-slate-200">p20≥${num(tacV3.p20_min_ratio, 2)} · disc ${num(tacV3.buy_discount_ratio, 2)} / dump ${num(tacV3.dump_buy_discount_ratio, 2)}</span>
            </div>
          </div>
        </div>

        <div class="bg-eveCard border border-eveBorder p-6 rounded-lg space-y-3">
          <div class="flex items-center justify-between gap-2">
            <span class="text-xs font-mono px-2 py-0.5 rounded bg-amber-950 text-eveAmber border border-amber-800 font-bold uppercase">Desk 3</span>
            <span class="text-sm font-mono font-bold text-white">${allocLabel('hold', hld)}</span>
          </div>
          <h3 class="text-lg font-bold text-white">Hold Desk (Swing Speculation)</h3>
          <div class="flex flex-wrap gap-1.5">
            ${renderSeparatorBadge(
              primaryGate('hold', `180d ≤ ${num(hld.max_vwap_ratio_180d, 2)}×`),
              'bg-amber-950/70 border-amber-700 text-eveAmber',
              TOOLTIPS.max_vwap_ratio_180d
            )}
            ${renderSeparatorBadge(
              `Floor ${pct(hld.min_margin)}`,
              'bg-slate-900 border-slate-700 text-slate-200',
              TOOLTIPS.margin_floor
            )}
          </div>
          <div class="border-t border-slate-800 pt-3 space-y-1.5 text-xs font-mono">
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.margin_floor}><span>Min Margin:</span><//>
              <span class="text-eveAmber font-semibold">${pct(hld.min_margin)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.max_vwap_ratio_180d}><span>180d / Price Band:</span><//>
              <span class="text-slate-200">≤${num(hld.max_vwap_ratio_180d, 2)} · ${num(hld.min_price_m, 0)}–${num(hld.max_price_m, 0)}M</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.line_cap_vol}><span>Line Cap & Vol Share:</span><//>
              <span class="text-slate-200">${fmtISK(hld.min_line_cap)}–${fmtISK(hld.max_line_cap)} · ≤${pct((hld.vol_pct ?? 0) * 100, 0)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.pricing_anchors}><span>Sell×180d:</span><//>
              <span class="text-slate-200">×${num(hldPricing.sell_vwap180_mult, 2)}</span>
            </div>
            <div class="flex justify-between text-slate-400">
              <${Tip} text=${TOOLTIPS.v3_dip_ask}><span>V3 Dip Guard:</span><//>
              <span class="text-slate-200">p20×${num(hldV3.hold_buy_p20_ratio, 2)}</span>
            </div>
          </div>
        </div>
      </div>

      <div class="bg-eveCard border border-eveBorder rounded-lg p-5 space-y-3">
        <div>
          <h3 class="text-sm font-bold text-white">Plain-English Parameter Glossary (With Examples)</h3>
          <p class="text-xs text-slate-400">
            Related settings grouped together so min/max limits and ratios are easier to read side by side.
          </p>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3 text-xs">
          ${PARAM_GROUPS.map(
            (g) => html`
              <div key=${g.id} class="bg-slate-950/70 border border-slate-800 rounded p-3 space-y-1.5">
                <div class="font-semibold text-white">${g.title}</div>
                <div class="font-mono text-[11px] text-eveCyan break-words">${g.params}</div>
                <p class="text-slate-300 leading-relaxed">${g.summary}</p>
                <p class="text-slate-500 leading-relaxed font-mono text-[11px]">${g.example}</p>
              </div>
            `
          )}
        </div>
      </div>
    </div>
  `;
}