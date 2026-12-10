"""Builds the static site into dist/. Prices come only from data/*.json, never from an LLM.

Styling: Tailwind classes in this file are compiled once into static/site.css (see README),
so visitors download a small CSS file instead of the Tailwind runtime.

Data: each data/<tool>.json is a pricing page of kind "credits" (plans with credit allowances)
or "usage" (per-minute pricing). data/compare.json lists comparison pages between two tools.
"""
import datetime
import hashlib
import html
import json
import re
import math
import pathlib
import shutil

ROOT = pathlib.Path(__file__).parent
DIST = ROOT / "dist"
SITE = "https://aistackprices.com"
e = html.escape
CHROME = {}  # nav links and stylesheet version, filled in main()


def cheapest(plans, credits_needed, annual):
    """Cheapest option whose monthly credits cover the need; None if no option does."""
    key = "annual_per_month" if annual else "monthly"
    fits = [p for p in plans if p["credits"] >= credits_needed]
    return min(fits, key=lambda p: p[key]) if fits else None


def cost(p, need, annual, ov):
    """Monthly cost of option p for `need` units, rounded to cents. Above its allowance only the plans in
    ov["per_unit"] can buy extra units, each at its own rate; any other plan that falls short cannot be used."""
    extra = max(0, need - p["credits"])
    if extra and p["name"] not in ov["per_unit"]:
        return math.inf
    return round(p["annual_per_month" if annual else "monthly"] + extra * ov["per_unit"].get(p["name"], 0), 2)


def cheapest_with_overage(plans, need, annual, ov):
    """Option with the lowest total (price + extra units); the first one wins a tie, like the page's JS sort."""
    return min(plans, key=lambda p: cost(p, need, annual, ov))


def calc_options(d):
    return d.get("tiers") or [p for p in d["plans"] if "credits" in p]


def self_check(d):
    if d["kind"] == "usage":
        lo, hi, typ = d["per_min_low"], d["per_min_high"], d.get("per_min_typical")
        assert 0 <= lo < hi, d["tool"]
        assert typ is None or lo <= typ <= hi, d["tool"]
        assert all(fee >= 0 for _, fee in d["fees"]), d["tool"]
        return
    for p in d["plans"]:
        if "monthly" in p and "annual_per_month" in p:
            assert p["annual_per_month"] <= p["monthly"], p["name"]
    assert sum(p.get("popular", False) for p in d["plans"]) <= 1
    if d.get("calculator") is False:  # plans with no published usage unit: no calculator to check
        assert all(0 < p["yearly"] < 12 * p["monthly"] for p in d["plans"] if "yearly" in p), d["tool"]
        return
    opts = sorted(calc_options(d), key=lambda p: p["credits"])
    assert len(opts) >= 2, d["tool"]
    for a, b in zip(opts, opts[1:]):
        assert a["credits"] < b["credits"] and a["monthly"] < b["monthly"], (a["name"], b["name"])
    # With prices rising with credits, the cheapest fit is the smallest option that covers the need.
    assert cheapest(opts, 0, False) is opts[0]
    assert cheapest(opts, opts[0]["credits"] + 1, False) is opts[1]
    assert cheapest(opts, opts[-1]["credits"], False) is opts[-1]
    assert cheapest(opts, opts[-1]["credits"] + 1, False) is None
    # Fixed example, so a broken overage formula fails the build whatever the data says.
    ex = [{"name": "S", "credits": 75, "monthly": 6, "annual_per_month": 5},
          {"name": "A", "credits": 275, "monthly": 22, "annual_per_month": 18.33},
          {"name": "B", "credits": 1238, "monthly": 99, "annual_per_month": 82.5}]
    xo = {"per_unit": {"A": 0.08, "B": 0.08}}
    assert cheapest_with_overage(ex, 300, False, xo)["name"] == "A" and cost(ex[1], 300, False, xo) == 24.00
    assert cost(ex[1], 300, True, xo) == 20.33 and cost(ex[1], 100, False, xo) == 22
    assert cost(ex[0], 76, False, xo) == math.inf and cheapest_with_overage(ex, 76, False, xo)["name"] == "A"
    assert cheapest_with_overage(ex, 50, False, xo)["name"] == "S"
    assert cheapest_with_overage(ex, 2000, False, xo)["name"] == "B"  # A: 22 + 1,725 x 0.08 = 160 > B: 99 + 762 x 0.08 = 159.96
    xo = {"per_unit": {"A": 0.08, "B": 0.01}}  # each plan its own rate: A 22 + 1,000 x 0.08 = 102 > B 99 + 37 x 0.01 = 99.37
    assert cost(ex[2], 1275, False, xo) == 99.37 and cheapest_with_overage(ex, 1275, False, xo)["name"] == "B"
    if "overage" in d:
        ov = d["overage"]
        rates = ov["per_unit"]
        assert ov["label"] and rates and all(r > 0 for r in rates.values()) and set(rates) <= {p["name"] for p in opts}, d["tool"]
        names = [p["name"] for p in opts]  # the plans that can buy extra units are the top ones, so every need has a price
        assert list(rates) == names[names.index(next(iter(rates))):], d["tool"]
        for n in (0, opts[0]["credits"], opts[-1]["credits"], opts[-1]["credits"] + 1000):
            for annual in (False, True):
                best = cheapest_with_overage(opts, n, annual, ov)
                fit = cheapest(opts, n, annual)  # a total with extra units never beats a plan that covers it all
                assert cost(best, n, annual, ov) < math.inf, (d["tool"], n)
                assert fit is None or cost(best, n, annual, ov) <= cost(fit, n, annual, ov), (d["tool"], n)
        assert cheapest_with_overage(opts, 0, False, ov) is opts[0]


def money(x):
    """1234 -> '1,234'; 29.99 -> '29.99'; 103.5 -> '103.50' (vendors publish some prices with cents)."""
    return f"{x:,.0f}" if x == int(x) else f"{x:,.2f}"


def fmt_date(iso):
    return datetime.date.fromisoformat(iso).strftime("%-d %B %Y")


FONT = ('<link rel="preconnect" href="https://fonts.googleapis.com">'
        '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
        '<link href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600;700&display=swap" rel="stylesheet">')


def page(title, desc, path, body, schema=None):
    assert 25 <= len(desc) <= 160, f"{path}: meta description is {len(desc)} chars, Bing wants 25-160"
    NAV, NAV_DESK, YEAR = CHROME["nav"], CHROME["nav_desk"], datetime.date.today().year
    CSS_V = CHROME["css_v"]  # changes whenever site.css changes, so browsers drop their cached copy
    ld = f'<script type="application/ld+json">{json.dumps(schema)}</script>' if schema else ""
    return f"""<!doctype html>
<html lang="en" class="bg-[#090A0F]"><head><meta charset="utf-8"><meta name='impact-site-verification' value='ed046205-69f1-43e8-9d53-db9f655c274a'>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)}</title>
<meta name="description" content="{e(desc)}">
<link rel="canonical" href="{SITE}{path}">
{FONT}<link rel="icon" href="/favicon.ico" sizes="48x48"><link rel="icon" href="/favicon-96.png" sizes="96x96" type="image/png"><link rel="icon" href="/favicon.svg" type="image/svg+xml"><link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="stylesheet" href="/site.css?v={CSS_V}">{ld}</head>
<body class="min-h-screen bg-[#090A0F] font-[Geist,system-ui,sans-serif] text-slate-300 antialiased">
<div aria-hidden="true" class="pointer-events-none fixed inset-x-0 top-0 h-[480px] bg-[radial-gradient(60%_60%_at_50%_0%,rgba(99,102,241,0.18),transparent)]"></div>
<header class="sticky top-0 z-30 border-b border-slate-800/80 bg-[#090A0F]/70 backdrop-blur-md">
 <div class="mx-auto flex h-16 max-w-6xl items-center justify-between gap-4 px-5">
  <a href="/" class="flex shrink-0 items-center gap-2 rounded font-semibold text-white focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-indigo-400">
   <img src="/mark.svg" alt="" width="28" height="28" class="h-7 w-7">AI Stack Prices</a>
  <nav aria-label="Main" class="hidden items-center gap-6 text-sm whitespace-nowrap text-slate-400 lg:flex">{NAV_DESK}</nav>
  <details data-menu class="relative lg:hidden">
   <summary aria-label="Menu" class="grid h-10 w-10 cursor-pointer list-none place-items-center rounded-lg border border-slate-700 text-slate-200 hover:border-slate-500 focus-visible:outline-2 focus-visible:outline-indigo-400 [&::-webkit-details-marker]:hidden">
    <svg aria-hidden="true" width="18" height="18" viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M2 4.5h14M2 9h14M2 13.5h14"/></svg></summary>
   <nav aria-label="Main" class="absolute right-0 mt-2 flex w-56 flex-col rounded-xl border border-slate-800 bg-slate-950 p-2 text-sm text-slate-300 shadow-2xl shadow-black/60 [&>a]:rounded-lg [&>a]:px-3 [&>a]:py-2.5 [&>a:hover]:bg-slate-800/70" onclick="if(event.target.closest('a'))this.parentElement.open=false">{NAV}</nav>
  </details>
 </div>
</header>
<main class="relative mx-auto max-w-6xl px-5">{body}</main>
<script>document.addEventListener('click',e=>document.querySelectorAll('details[data-menu][open]').forEach(d=>{{if(!d.contains(e.target))d.open=false}}))</script>
<p class="relative mt-16 px-5 pb-4 text-center text-[11px] text-slate-500 min-[340px]:text-xs sm:text-sm">Independent. Prices copied from official pricing pages.</p>
<footer class="relative border-t border-slate-800/80">
 <p class="px-5 py-6 text-center text-sm text-slate-400">&copy; {YEAR} AI Stack Prices</p>
</footer>
</body></html>"""


def plan_card(p, link, monthly_only=False, cur="$"):
    pop = p.get("popular", False)
    ring = ("bg-gradient-to-b from-indigo-500 via-violet-500 to-indigo-500/20 shadow-[0_0_40px_-8px_rgba(139,92,246,0.55)]"
            if pop else "bg-slate-800")
    badge = ('<span class="whitespace-nowrap rounded-full bg-indigo-500/15 px-2.5 py-0.5 text-xs font-medium text-indigo-300">'
             'Most popular</span>') if pop else ""
    if "price" in p:  # usage-based plans publish a text price, e.g. "$29/month" or "Custom"
        price = (f'<p class="mt-4 text-3xl font-semibold tracking-tight text-balance text-white tabular-nums">{e(p["price"])}</p>'
                 f'<p class="mt-1 text-xs text-slate-500">{e(p.get("price_note", ""))}</p>')
    elif "yearly" in p:  # the vendor publishes a yearly total, not a per-month share, so it is shown per year
        y = money(p["yearly"])
        price = (f'<p class="mt-4 flex items-baseline gap-1"><span class="text-4xl font-semibold tracking-tight text-white tabular-nums" '
                 f'data-annual="{y}" data-monthly="{money(p["monthly"])}">{cur}{y}</span>'
                 f'<span class="text-sm text-slate-400" data-unit data-annual-unit="/year" data-monthly-unit="/month">/year</span></p>'
                 f'<p class="mt-1 text-xs text-slate-500" data-note data-annual-note="billed yearly" '
                 f'data-monthly-note="or {cur}{y} billed yearly">billed yearly</p>')
    elif p["monthly"] and (monthly_only or "annual_per_month" not in p):
        a = p.get("annual_per_month", p["monthly"])
        note = (f"or {cur}{money(a)}/month billed yearly" if a != p["monthly"] else
                "billed monthly" if monthly_only else "monthly billing only")
        price = (f'<p class="mt-4 flex items-baseline gap-1"><span class="text-4xl font-semibold tracking-tight text-white tabular-nums">{cur}{money(p["monthly"])}</span>'
                 f'<span class="text-sm text-slate-400">/month</span></p><p class="mt-1 text-xs text-slate-500">{e(note)}</p>')
    elif p["monthly"]:
        a = p["annual_per_month"]
        # A yearly price with cents is the vendor's rounded share of the yearly bill, so x12 would not be the real total.
        yr = f"billed yearly, {cur}{a * 12:,}/year" if a == int(a) else "billed yearly"
        if "annual_alt" in p:  # the vendor is A/B testing two yearly prices; show both, the page notes say why
            yr = f"billed yearly; some visitors see {cur}{money(p['annual_alt'])}/month"
        price = (f'<p class="mt-4 flex items-baseline gap-1"><span class="text-4xl font-semibold tracking-tight text-white tabular-nums" '
                 f'data-annual="{money(a)}" data-monthly="{money(p["monthly"])}">{cur}{money(a)}</span>'
                 f'<span class="text-sm text-slate-400">/month</span></p>'
                 f'<p class="mt-1 text-xs text-slate-500" data-note data-annual-note="{yr}" '
                 f'data-monthly-note="billed monthly">{yr}</p>')
    else:
        price = (f'<p class="mt-4 flex items-baseline gap-1"><span class="text-4xl font-semibold tracking-tight text-white">{cur}0</span>'
                 '<span class="text-sm text-slate-400">/month</span></p><p class="mt-1 text-xs text-slate-500">no payment needed</p>')
    feats = "".join(f'<li class="flex gap-2"><span aria-hidden="true" class="text-indigo-400">✓</span>{e(f)}</li>'
                    for f in p["features"])
    rows = "".join(f'<div class="flex justify-between gap-3"><dt class="text-slate-400">{e(k)}</dt>'
                   f'<dd class="text-right font-medium text-white tabular-nums">{e(v)}</dd></div>' for k, v in p.get("rows", []))
    btn = ("bg-gradient-to-r from-indigo-500 to-violet-500 text-white hover:from-indigo-400 hover:to-violet-400"
           if pop else "border border-slate-700 text-slate-200 hover:border-slate-500 hover:text-white")
    return f"""<article data-plan="{e(p['name'])}" class="rounded-2xl p-px {ring}">
 <div class="flex h-full flex-col rounded-[15px] bg-slate-900/80 p-6 backdrop-blur-md">
  <div class="flex items-center justify-between gap-2"><h3 class="text-lg font-semibold text-white">{e(p['name'])}</h3>{badge}</div>
  {price}
  {f'<dl class="mt-5 space-y-1 border-y border-slate-800 py-4 text-sm">{rows}</dl>' if rows else '<div class="mt-5 border-t border-slate-800"></div>'}
  <ul class="mt-4 flex-1 space-y-2 text-sm text-slate-300">{feats}</ul>
  <a href="{e(link)}" rel="nofollow sponsored" class="mt-6 block rounded-lg px-4 py-2.5 text-center text-sm font-medium transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-400 {btn}">{e(p.get('cta', 'Choose ' + p['name']))}</a>
 </div>
</article>"""


H1 = "bg-gradient-to-r from-white via-slate-200 to-indigo-400 bg-clip-text font-semibold tracking-tight text-balance text-transparent"
H2 = "text-center text-3xl font-semibold tracking-tight text-balance text-white"
PANEL = "rounded-2xl border border-slate-800 bg-slate-900/60 backdrop-blur-md"
CTA = ("inline-block rounded-lg bg-gradient-to-r from-indigo-500 to-violet-500 px-5 py-2.5 font-medium text-white "
       "hover:from-indigo-400 hover:to-violet-400 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-400")
LINK = "text-indigo-300 underline decoration-indigo-500/40 underline-offset-4 hover:text-white"
NUM = ("rounded-md border border-slate-700 bg-slate-950 px-2 py-1 text-right font-medium text-white tabular-nums "
       "focus-visible:outline-2 focus-visible:outline-indigo-400")
SEG = ("rounded-md px-3 py-1.5 whitespace-nowrap text-slate-400 focus-visible:outline-2 focus-visible:outline-indigo-400 "
       "aria-pressed:bg-indigo-500 aria-pressed:text-white")
TABLE = "w-full text-left text-sm"
TH = "py-3 pr-4 font-normal text-slate-400"
TD = "py-3 font-medium text-white tabular-nums"


def poss(name):
    return name + ("'" if name.endswith("s") else "'s")  # ElevenLabs' pricing, Make's pricing


def link_of(d):
    return d["affiliate_url"] or d["source_url"]


def hero(checked, h1, h1_size, lede, extra=""):
    return f"""
<section class="pt-12 pb-10 text-center sm:pt-20">
 <p class="inline-flex items-center gap-2 rounded-full border border-slate-800 bg-slate-900/70 px-3.5 py-1 text-xs text-slate-300 backdrop-blur-md">
  <span class="relative flex h-2 w-2"><span class="absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-60 motion-safe:animate-ping"></span><span class="relative inline-flex h-2 w-2 rounded-full bg-emerald-400"></span></span>
  Prices checked {checked}</p>
 <h1 class="mx-auto mt-6 {H1} {h1_size}">{e(h1)}</h1>
 <p class="mx-auto mt-5 max-w-2xl text-lg text-pretty text-slate-400">{lede}</p>{extra}
</section>"""


def compare_btn(d):
    """Outline button from a tool page to its comparison page (set in main from data/compare.json)."""
    if not d.get("compare_with"):
        return ""
    slug, label = d["compare_with"]
    return (f'\n <a href="/{slug}/" class="mt-8 inline-block rounded-lg border border-slate-700 bg-slate-900/60 px-5 py-2.5 text-sm font-medium text-slate-200 '
            f'hover:border-indigo-400/60 hover:text-white focus-visible:outline-2 focus-visible:outline-indigo-400">Compare {e(label)}</a>')


def related_links(d):
    """Small text links under the compare button: other comparisons with this tool, and, when this tool has no
    affiliate link, the pricing pages of tools in its category that do (set in main)."""
    return "".join(f'''
 <p class="mt-2 text-center text-sm"><a class="{LINK}" href="/{slug}/">{e(label)}</a></p>''' for slug, label in d.get("related", []))


def faq_block(faq):
    """FAQ section plus its FAQPage JSON-LD."""
    items = "".join(f"""<details class="group rounded-xl border border-slate-800 bg-slate-900/60 px-5 py-4 backdrop-blur-md">
<summary class="flex cursor-pointer list-none justify-between gap-4 rounded font-medium text-white focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-indigo-400">{e(q)}<span aria-hidden="true" class="text-slate-500 transition-transform group-open:rotate-45">+</span></summary>
<p class="mt-3 text-sm leading-relaxed text-slate-400">{e(a)}</p></details>""" for q, a in faq)
    schema = {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in faq]}
    return f"""
<section aria-labelledby="faq-h" class="mx-auto mt-16 max-w-3xl">
 <h2 id="faq-h" class="{H2}">Questions people ask</h2>
 <div class="mt-8 space-y-3">{items}</div>
</section>""", schema


def page_end(tools, cta=True):
    """End of a tool page: an optional button to the vendor, plus the affiliate disclosure once a page has affiliate links.
    How prices are collected is explained once, on the homepage."""
    btn = (f'<a href="{e(link_of(tools[0]))}" rel="nofollow sponsored" class="{CTA}">See {e(poss(tools[0]["tool"]))} current pricing</a>'
           if cta else "")
    note = ('<p class="mt-4 text-xs text-slate-500">Some links on this page are affiliate links: if you buy through them we may '
            'earn a commission, at no extra cost to you. It never changes the prices shown.</p>'
            if any(d["affiliate_url"] for d in tools) else "")
    return f'<section class="mt-16 text-center">{btn}{note}</section>' if btn or note else ""


def source_lede(d):
    return e(d["lede"])  # the source is named once, in the "How we get these numbers" box at the end


def credits_page(d):
    plans, opts = d["plans"], calc_options(d)
    tool = e(d["tool"])
    link = link_of(d)
    checked = fmt_date(d["checked"])
    monthly_only = d.get("monthly_only", False)
    cur = d.get("currency", "$")
    calc = d.get("calculator", True)  # False: the vendor publishes no usage unit, so plans and billing toggle only
    top = max((p["credits"] for p in opts), default=0)
    paid = [p for p in plans if p.get("monthly")]  # "Custom" plans have a text price, no monthly
    lo, hi = paid[0], paid[-1]
    faq_html, schema = faq_block(d["faq"])
    calc_data = json.dumps([{"name": p["name"], "label": p["name"] if "tiers" in d else p["name"] + " plan",
                             "credits": p["credits"], "monthly": p["monthly"],
                             "annual_per_month": p.get("annual_per_month", p["monthly"])} for p in opts])
    cards = "".join(plan_card(p, link, monthly_only, cur) for p in plans)
    # Centered rows so a short last row sits in the middle, never hanging on the left.
    cols = ("*:w-full sm:max-lg:*:w-[calc(50%-0.625rem)] lg:max-[1399px]:*:w-[calc(33.333%-0.834rem)] min-[1400px]:*:w-[calc(16.666%-1.042rem)] min-[1400px]:relative min-[1400px]:left-1/2 min-[1400px]:w-[min(calc(100vw-3rem),88rem)] min-[1400px]:-translate-x-1/2 min-[1400px]:[&_article>div]:p-5 min-[1400px]:[&_article_.text-4xl]:text-3xl"
            if len(plans) == 6  # 2+2+2, then 3+3, then all 6 in one row (wide screens only, where they fit)
            else "max-xl:flex-col max-xl:items-center *:w-full *:max-w-md xl:*:max-w-none xl:*:w-[calc(20%-1rem)]" if len(plans) >= 5  # 5 never splits evenly: one per row, then all 5 in one row
            else "*:w-full sm:*:w-[calc(50%-0.625rem)] lg:*:w-[calc(25%-0.9375rem)]" if len(plans) == 4  # 2+2, then 4 in a row
            else "mx-auto max-w-3xl *:w-full md:*:w-[calc(50%-0.625rem)]" if len(plans) == 2
            else "*:w-full md:*:w-[calc(33.333%-0.834rem)]")
    yearly_only = d.get("yearly_only", False)  # the vendor page shows yearly billing prices only, so no toggle
    toggle = "" if monthly_only or yearly_only else f"""
  <div role="group" aria-label="Billing period" class="inline-flex rounded-lg border border-slate-700 bg-slate-950/60 p-1 text-sm">
   <button type="button" id="yr" aria-pressed="true" class="{SEG}">{e(d["yearly_label"])}</button>
   <button type="button" id="mo" aria-pressed="false" class="{SEG}">Monthly</button>
  </div>"""
    if "tiers" in d:
        hint = "The tier that fits your usage is highlighted in the table below as you move the calculator."
        rows = "".join(f'<tr data-tier="{e(t["name"])}" class="border-t border-slate-800">'
                       f'<th scope="row" class="py-2.5 pr-4 pl-3 font-normal">{e(t["name"])}</th>'
                       f'<td class="py-2.5 pr-4 tabular-nums">{t["credits"]:,}</td>'
                       f'<td class="py-2.5 pr-3 text-right font-medium text-white tabular-nums">{cur}{money(t["monthly"])}/mo</td></tr>'
                       for t in d["tiers"])
        tiers = f"""
 <div class="mx-auto mt-12 max-w-2xl {PANEL} p-3 sm:p-5">
  <h3 class="px-3 pt-2 text-lg font-semibold text-white">{e(d["tiers_title"])}</h3>
  <table class="mt-3 {TABLE}">
   <thead class="text-xs text-slate-500"><tr><th scope="col" class="py-2 pr-4 pl-3 font-normal">Tier</th><th scope="col" class="py-2 pr-4 font-normal">{e(d.get("unit_label", "Credits"))}</th><th scope="col" class="py-2 pr-3 text-right font-normal">Monthly price</th></tr></thead>
   <tbody class="text-slate-300">{rows}</tbody>
  </table>
 </div>"""
    else:
        hint = "The plan that fits your usage gets a green outline as you move the calculator."
        tiers = ""
    calc_html = "" if not calc else f"""

<section aria-labelledby="calc-h" class="mx-auto max-w-4xl {PANEL} p-6 shadow-[0_0_60px_-20px_rgba(99,102,241,0.45)] sm:p-8">
 <div class="flex flex-wrap items-center justify-between gap-4">
  <h2 id="calc-h" class="text-xl font-semibold text-white">Cost calculator</h2>{toggle}
 </div>
 <div class="mt-8 grid gap-8 md:grid-cols-[1fr_auto] md:items-end">
  <div>
   <div class="flex items-baseline justify-between gap-3">
    <label for="range" class="text-sm text-slate-400">{e(d["calc_label"])}</label>
    <input id="need" type="number" min="0" inputmode="numeric" value="150" aria-label="{e(d["calc_label"])}" class="w-24 {NUM}">
   </div>
   <input id="range" type="range" min="0" max="{top}" step="5" value="150" class="mt-4 w-full accent-indigo-500">
   <div class="mt-1 flex justify-between text-xs text-slate-500 tabular-nums"><span>0</span><span>{top:,}</span></div>
  </div>
  <div aria-live="polite" class="md:min-w-56 md:text-right">
   <p class="text-sm text-slate-400">Estimated cost</p>
   <p id="price" class="mt-1 text-5xl font-semibold tracking-tight text-white tabular-nums"></p>
   <p id="plan" class="mt-2 text-sm text-slate-400"></p>
  </div>
 </div>
 <p class="mt-6 text-xs text-slate-500">{e(d["calc_note"])}</p>
</section>"""
    plans_top = (f'<p class="mt-3 text-center text-slate-400">{hint}</p>' if calc
                 else f'<div class="mt-6 flex justify-center">{toggle}</div>')
    body = hero(checked, f"{d['tool']} pricing and real costs", ("text-2xl min-[400px]:text-4xl sm:text-5xl" if len(d["tool"]) > 14 else ("text-3xl min-[400px]:text-4xl" if len(d["tool"]) > 8 else "text-4xl") + " sm:text-5xl lg:text-6xl"), source_lede(d)) + calc_html + f"""

<section aria-labelledby="plans-h" class="mt-16">
 <h2 id="plans-h" class="{H2}">All {tool}&nbsp;plans</h2>
 {plans_top}
 <div class="mt-10 flex flex-wrap justify-center gap-5 {cols}">{cards}</div>{tiers}
 <p class="mx-auto mt-6 max-w-3xl text-center text-sm text-slate-500">{e(d["after_plans"])}</p>
 <div class="text-center">{compare_btn(d)}</div>{related_links(d)}{f'''
 <p class="mt-6 text-center text-sm"><a class="{LINK}" href="/{d["per_minute"]["slug"]}/">{tool} cost per minute on every plan</a></p>''' if "per_minute" in d else ""}{f'''
 <p class="mt-2 text-center text-sm"><a class="{LINK}" href="/{d["free_page"]["slug"]}/">Is {tool} free?</a></p>''' if "free_page" in d else ""}{"".join(f'''
 <p class="mt-2 text-center text-sm"><a class="{LINK}" href="/{ap["slug"]}/">{e(ap["link"])}</a></p>''' for ap in d.get("answer_pages", []))}
</section>
{faq_html}
{page_end([d], cta=False)}

<script>
const P={calc_data},O={json.dumps(d.get("overage"))},C={json.dumps(cur)},R=document.getElementById('range'),N=document.getElementById('need'),Y=document.getElementById('yr'),M=document.getElementById('mo');
let yearly={'false' if monthly_only else 'true'};
const HI=['bg-indigo-500/15','text-white'],$=v=>v.toLocaleString('en-US',{{minimumFractionDigits:v%1?2:0,maximumFractionDigits:2}});
// Same formula as cost() in build.py: plan price plus every unit above its allowance, rounded to cents.
const cost=(p,n,k)=>p.credits>=n||p.name in O.per_unit?Math.round((p[k]+Math.max(0,n-p.credits)*(O.per_unit[p.name]||0))*100)/100:Infinity;
function run(){{document.querySelectorAll('[data-annual]').forEach(s=>s.textContent=C+s.dataset[yearly?'annual':'monthly']);
document.querySelectorAll('[data-note]').forEach(s=>s.textContent=s.dataset[yearly?'annualNote':'monthlyNote']);
document.querySelectorAll('[data-unit]').forEach(s=>s.textContent=s.dataset[yearly?'annualUnit':'monthlyUnit']);
if(!R)return;  // page without a calculator: only the billing toggle
const n=Math.max(0,+N.value||0),k=yearly?'annual_per_month':'monthly',
f=O?[...P].sort((a,b)=>cost(a,n,k)-cost(b,n,k))[0]:P.filter(p=>p.credits>=n).sort((a,b)=>a[k]-b[k])[0],x=O?Math.max(0,n-f.credits):0;
document.querySelectorAll('article[data-plan]').forEach(c=>{{const on=!!f&&c.dataset.plan===f.name;['outline-2','outline-emerald-400','outline-offset-4'].forEach(x=>c.classList.toggle(x,on));}});
document.querySelectorAll('tr[data-tier]').forEach(r=>{{const on=!!f&&r.dataset.tier===f.name;HI.forEach(x=>r.classList.toggle(x,on));r.toggleAttribute('data-picked',on);}});
document.getElementById('price').textContent=f?C+$(x?cost(f,n,k):f[k])+'/mo':'Custom';
document.getElementById('plan').textContent=x?f.label+' '+C+$(f[k])+' + '+x.toLocaleString('en-US')+' '+O.label+(x>1&&!O.label.endsWith('s')?'s':'')+' × '+C+O.per_unit[f.name]+' = '+C+$(cost(f,n,k))+'/mo'+(yearly?', plan billed yearly.':'.'):f?(f.label+(yearly&&f[k]%1?', billed yearly.':', '+C+$(f[k]*12)+' a year'+(yearly?' paid up front.':' if you stay 12 months.'))):'Above the largest plan. Ask {tool} sales for a quote.';}}
if(R){{R.oninput=()=>{{N.value=R.value;run();}};N.oninput=()=>{{R.value=Math.min(+N.value||0,{top});run();}};}}
function bill(y){{yearly=y;Y.setAttribute('aria-pressed',y);M.setAttribute('aria-pressed',!y);run();}}
if(Y){{Y.onclick=()=>bill(true);M.onclick=()=>bill(false);}}run();
</script>"""
    title = f"{d['tool']} Pricing {d['checked'][:4]}: Plans, {d.get('unit_label', 'Credits')} & Cost Calculator"
    free = "Free, then " if any(p.get("monthly") == 0 for p in plans) else ""
    ys = sorted({p["annual_per_month"] for p in paid if "annual_per_month" in p})
    yearly = ("" if all(p.get("annual_per_month", p["monthly"]) == p["monthly"] for p in paid) else f" (or {cur}{money(ys[0])}/mo yearly)" if len(ys) == 1
              else f" (or {cur}{money(ys[0])}-{cur}{money(ys[-1])}/mo yearly)")
    desc = (f"{d['tool']} pricing checked {checked}: {free}{cur}{money(lo['monthly'])}-{cur}{money(hi['monthly'])}/mo"
            f"{' billed yearly' if yearly_only else yearly}. {d.get('unit_label', 'Credits')} per plan and a calculator.")
    if not calc:
        title = f"{d['tool']} Pricing {d['checked'][:4]}: Plans, Monthly and Yearly Prices"
        desc = (f"{d['tool']} pricing checked {checked}: {free}{cur}{money(lo['monthly'])}/mo"
                + (f" or {cur}{money(lo['yearly'])}/year" if "yearly" in lo else "") + ". What every plan includes.")
    return page(title, desc, f"/{d['slug']}/", body, schema)


def usage_page(d):
    tool = e(d["tool"])
    checked = fmt_date(d["checked"])
    lo, hi, typ = d["per_min_low"], d["per_min_high"], d.get("per_min_typical")
    faq_html, schema = faq_block(d["faq"])
    fees = "".join(f'<button type="button" data-fee="{fee}" aria-pressed="{"true" if i == 0 else "false"}" class="{SEG}">'
                   f'{e(name)}{f", ${fee:,}/mo" if fee else ""}</button>' for i, (name, fee) in enumerate(d["fees"]))
    fees = (f'<div role="group" aria-label="Monthly package" class="inline-flex flex-wrap rounded-lg border border-slate-700 '
            f'bg-slate-950/60 p-1 text-sm">{fees}</div>') if fees else ""
    comps = "".join(f'<tr class="border-t border-slate-800"><th scope="row" class="{TH}">{e(k)}</th>'
                    f'<td class="{TD} text-right">{e(v)}</td></tr>' for k, v in d["components"])
    n = len(d["plans"])
    widths = ("*:w-full sm:*:w-[calc(50%-0.625rem)] lg:*:w-[calc(25%-0.9375rem)]" if n >= 4
              else "*:w-full md:*:w-[calc(50%-0.625rem)]")
    cards = "".join(plan_card(p, link_of(d)) for p in d["plans"])
    calc = json.dumps({"lo": lo, "hi": hi, "typ": typ, "typLabel": d.get("typical_label", ""),
                       "fee": d["fees"][0][1] if d["fees"] else 0})
    body = hero(checked, f"{d['tool']} pricing and real costs", "text-4xl sm:text-5xl lg:text-6xl", source_lede(d)) + f"""

<section aria-labelledby="calc-h" class="mx-auto max-w-4xl {PANEL} p-6 shadow-[0_0_60px_-20px_rgba(99,102,241,0.45)] sm:p-8">
 <div class="flex flex-wrap items-center justify-between gap-4">
  <h2 id="calc-h" class="text-xl font-semibold text-white">Cost calculator</h2>{fees}
 </div>
 <div class="mt-8 grid gap-8 md:grid-cols-[1fr_auto] md:items-end">
  <div>
   <div class="flex items-baseline justify-between gap-3">
    <label for="range" class="text-sm text-slate-400">Call minutes each month</label>
    <input id="need" type="number" min="0" step="100" inputmode="numeric" value="1000" aria-label="Call minutes per month" class="w-28 {NUM}">
   </div>
   <input id="range" type="range" min="0" max="20000" step="100" value="1000" class="mt-4 w-full accent-indigo-500">
   <div class="mt-1 flex justify-between text-xs text-slate-500 tabular-nums"><span>0</span><span>20,000</span></div>
  </div>
  <div aria-live="polite" class="md:min-w-64 md:text-right">
   <p class="text-sm text-slate-400">Estimated cost</p>
   <p id="price" class="mt-1 text-4xl font-semibold tracking-tight text-balance text-white tabular-nums sm:text-5xl"></p>
   <p id="typ" class="mt-2 text-sm text-slate-300"></p>
   <p id="plan" class="mt-1 text-sm text-slate-400"></p>
  </div>
 </div>
</section>

<section aria-labelledby="plans-h" class="mt-16">
 <h2 id="plans-h" class="{H2}">{tool} plans</h2>
 <div class="mx-auto mt-10 flex {"max-w-4xl" if n < 4 else ""} flex-wrap justify-center gap-5 {widths}">{cards}</div>
 <p class="mx-auto mt-6 max-w-3xl text-center text-sm text-slate-500">{e(d["after_plans"])}</p>
 <div class="text-center">{compare_btn(d)}</div>{related_links(d)}{f'''
 <p class="mt-6 text-center text-sm"><a class="{LINK}" href="/{d["free_page"]["slug"]}/">Is {tool} free?</a></p>''' if "free_page" in d else ""}
</section>

<section aria-labelledby="comp-h" class="mx-auto mt-16 max-w-4xl">
 <div class="{PANEL} p-6 sm:p-8">
  <h2 id="comp-h" class="text-xl font-semibold text-balance text-white">{e(d["components_title"])}</h2>
  <table class="mt-4 {TABLE}"><tbody>{comps}</tbody></table>
  <p class="mt-6 border-t border-slate-800 pt-6 text-xs text-slate-500">{e(d["calc_note"])}</p>
 </div>
</section>
{faq_html}
{page_end([d], cta=False)}

<script>
const C={calc},R=document.getElementById('range'),N=document.getElementById('need');
let fee=C.fee;
const $=v=>'$'+Math.round(v).toLocaleString('en-US');
function run(){{const n=Math.max(0,+N.value||0),a=$(n*C.lo+fee),b=$(n*C.hi+fee);
document.getElementById('price').textContent=(a===b?a:a+' to '+b)+'/mo';
document.getElementById('typ').textContent=C.typ===null?'':C.typLabel+': '+$(n*C.typ+fee)+'/mo';
document.getElementById('plan').textContent=n.toLocaleString('en-US')+' minutes at about $'+C.lo.toFixed(2)+' to $'+C.hi.toFixed(2)+' a minute'+(fee?', plus $'+fee+' a month.':'.');}}
R.oninput=()=>{{N.value=R.value;run();}};N.oninput=()=>{{R.value=Math.min(+N.value||0,20000);run();}};
document.querySelectorAll('[data-fee]').forEach(b=>b.onclick=()=>{{fee=+b.dataset.fee;document.querySelectorAll('[data-fee]').forEach(x=>x.setAttribute('aria-pressed',x===b));run();}});
run();
</script>"""
    title = f"{d['tool']} Pricing {d['checked'][:4]}: Cost per Minute & Calculator"
    desc = (f"{d['tool']} pricing checked {checked}: ${lo:g} to ${hi:g} per minute. "
            "What makes up the price and a monthly cost calculator.")
    return page(title, desc, f"/{d['slug']}/", body, schema)


def compare_page(c, ds):
    keys = list(dict.fromkeys(k for d in ds for k in d["compare"]))
    rows = "".join(
        f'<tr class="border-t border-slate-800 max-sm:block max-sm:py-3"><th scope="row" class="{TH} max-sm:block max-sm:py-1 max-sm:font-medium max-sm:text-slate-200 sm:w-1/4">{e(k)}</th>'
        + "".join(f'<td class="py-3 pr-4 align-top text-slate-300 max-sm:block max-sm:py-1"><span class="text-slate-500 sm:hidden">{e(d["tool"])}: </span>'
                  f'{e(d["compare"].get(k, "Not listed"))}</td>' for d in ds)
        + "</tr>" for k in keys)
    cards = "".join(f"""<article class="{PANEL} p-6">
  <h3 class="text-lg font-semibold text-white">{e(d['tool'])}</h3>
  <p class="mt-1 text-xs text-slate-500">Prices checked {fmt_date(d['checked'])}</p>
  <div class="mt-5 flex flex-wrap items-center gap-x-5 gap-y-3 text-sm">
   <a href="{e(link_of(d))}" rel="nofollow sponsored" class="{CTA}">See {e(poss(d['tool']))} current pricing</a>
   <a href="/{e(d['slug'])}/" class="{LINK}">{e(d['tool'])} pricing and calculator</a>
  </div>
 </article>""" for d in ds)
    tools_txt = lambda xs: xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]
    names = " vs ".join(d["tool"] for d in ds)
    checked = fmt_date(min(d["checked"] for d in ds))
    lede = f'{e(tools_txt([d["tool"] for d in ds]))} pricing side by side.'
    curs = {d.get("currency", "$") for d in ds}
    if len(curs) > 1:  # never convert: each vendor's own currency, said plainly
        names_of = {"$": "US dollars ($)", "€": "euros (€)"}
        by_cur = [f'{e(tools_txt([d["tool"] for d in ds if d.get("currency", "$") == cur]))} in {names_of.get(cur, cur)}' for cur in sorted(curs, key=lambda c: c != "€")]
        lede += f' Prices are listed: {"; ".join(by_cur)}. We show each as published and do not convert them.'

    body = hero(checked, f"{names} pricing", ("text-xl min-[400px]:text-3xl sm:text-4xl xl:text-5xl" if len(names) > 30 else ("text-3xl min-[400px]:text-4xl" if len(names) > 20 else "text-4xl") + " sm:text-5xl lg:text-6xl"), lede) + f"""

<section aria-labelledby="cmp-h" class="mx-auto max-w-4xl {PANEL} p-6 sm:p-8">
 <h2 id="cmp-h" class="text-xl font-semibold text-white">Side by side</h2>
 <table class="mt-4 {TABLE}">
  <thead class="text-xs text-slate-500 max-sm:sr-only"><tr><th scope="col" class="py-2 pr-4 font-normal">&nbsp;</th>{"".join(f'<th scope="col" class="py-2 pr-4 font-normal">{e(d["tool"])}</th>' for d in ds)}</tr></thead>
  <tbody>{rows}</tbody>
 </table>
</section>

<section class="mx-auto mt-10 grid max-w-4xl gap-5 {"lg:grid-cols-3" if len(ds) == 3 else "md:grid-cols-2"}">{cards}</section>
{page_end(ds, cta=False)}"""
    title = f"{names} Pricing {max(d['checked'] for d in ds)[:4]}: Plans and Costs Side by Side"
    desc = f"{names} pricing side by side, copied from each official pricing page. Checked {checked}."
    return page(title, desc, f"/{c['slug']}/", body)


COMPARES = []  # data/compare.json, filled in main()
CATEGORIES = [
    ("app-builders", "AI app builders", "Build apps by describing them. Compare plans, credits and what a month of building really costs.",
     ["base44", "lovable"], "base44-vs-lovable"),
    ("website-builders", "Website builders", "Design and host websites without code. Compare plans, bandwidth and AI credits, and what your site will cost.",
     ["webflow", "framer"], "webflow-vs-framer"),
    ("voice-agents", "AI voice agents", "Phone agents billed by the minute. See the per-minute rate and your bill for your call volume.",
     ["retell", "vapi", "elevenlabs-agents"], "vapi-vs-retell-ai-vs-elevenlabs"),
    ("automation", "Automation", "Workflow automation billed by runs, credits or tasks. See what your monthly volume costs.",
     ["n8n", "make", "zapier"], "n8n-vs-make-vs-zapier"),
    ("ai-voices", "AI voices", "Text to speech for voiceovers and apps. Compare credits and characters per plan, and what your monthly audio costs.",
     ["elevenlabs", "speechify"], "elevenlabs-vs-speechify"),
    ("ai-video", "AI video", "AI avatar videos, short clips cut from long videos and AI-generated video. Compare credits per plan and what a month of video costs.",
     ["synthesia", "opusclip", "higgsfield", "invideo", "descript", "veed"], "synthesia-vs-opusclip-vs-higgsfield"),
    ("ai-presentations", "AI presentations", "AI-made slide decks, docs and simple websites. Compare credits per plan and what a year of creating costs.",
     ["gamma"], None),
]


def categories_menu(tools, a_cls):
    """Desktop header: one "Categories" button that opens all categories, so the header stays short as categories grow."""
    items = "".join(f'<a href="/#{cid}" class="rounded-lg px-3 py-2.5 hover:bg-slate-800/70 focus-visible:outline-2 focus-visible:outline-indigo-400">'
                    f'<span class="block font-medium text-white">{e(title)}</span>'
                    f'<span class="mt-0.5 block text-xs text-slate-400">{e(", ".join(tools[k]["tool"] for k in keys))}</span></a>'
                    for cid, title, _, keys, _ in CATEGORIES)
    return (f'<details data-menu class="relative"><summary class="{a_cls} flex cursor-pointer list-none items-center gap-1 [&::-webkit-details-marker]:hidden">Categories'
            '<svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M3 4.5 6 7.5 9 4.5"/></svg></summary>'
            '<div class="absolute right-0 z-40 mt-3 grid w-72 grid-cols-1 gap-1 rounded-xl border border-slate-800 bg-slate-950 p-2 whitespace-normal shadow-2xl shadow-black/60" '
            f'onclick="if(event.target.closest(\'a\'))this.parentElement.open=false">{items}</div></details>')


def home_page(tools):
    latest = fmt_date(max(d["checked"] for d in tools.values()))
    short = {cid: title.removeprefix("AI ").capitalize() for cid, title, *_ in CATEGORIES}
    cards = ""
    for cid, title, blurb, keys, vs in CATEGORIES:
        rows = "".join(f'<li><a href="/{tools[k]["slug"]}/" class="flex justify-between gap-3 rounded-lg px-3 py-2 text-slate-200 hover:bg-slate-800/60 hover:text-white">'
                       f'{e(tools[k]["tool"])} pricing<span class="text-slate-500">{e(start_price(tools[k]))}</span></a></li>' for k in keys)
        vs_names = [tools[k]["tool"] for k in next(c.get("tools", [c.get("a"), c.get("b")]) for c in COMPARES if c["slug"] == vs)] if vs else []
        compare = f'<a href="/{vs}/" class="mt-4 {LINK} text-sm">Compare {e(", ".join(vs_names[:-1]) + " and " + vs_names[-1])}</a>' if vs else ""
        cards += f"""<article id="{cid}" class="scroll-mt-16 {PANEL} flex flex-col p-6 transition-colors hover:border-indigo-500/50">
 <h3 class="text-lg font-semibold text-white">{e(title)}</h3>
 <p class="mt-2 text-sm text-slate-400">{e(blurb)}</p>
 <ul class="mt-5 flex-1 space-y-1 text-sm">{rows}</ul>
 {compare}
</article>"""
    widget = {k: widget_data(tools[k]) for *_, keys, _ in CATEGORIES for k in keys}
    cats = {cid: keys for cid, _, _, keys, _ in CATEGORIES}
    cat_tabs = "".join(f'<button type="button" data-cat="{cid}" aria-pressed="{str(i == 0).lower()}" class="{SEG}">{e(short[cid])}</button>'
                       for i, cid in enumerate(cats))
    tabs = "".join(f'<button type="button" data-tool="{k}" aria-pressed="false" class="{SEG} flex-1">{e(tools[k]["tool"])}</button>'
                   for k in widget)
    body = f"""
<section class="pt-12 pb-10 text-center sm:pt-20">
 <p class="inline-flex items-center gap-2 rounded-full border border-slate-800 bg-slate-900/70 px-3.5 py-1 text-xs text-slate-300 backdrop-blur-md">
  <span class="relative flex h-2 w-2"><span class="absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-60 motion-safe:animate-ping"></span><span class="relative inline-flex h-2 w-2 rounded-full bg-emerald-400"></span></span>
  Prices checked {latest}</p>
 <h1 class="mx-auto mt-6 {H1} text-3xl min-[400px]:text-4xl sm:text-5xl lg:text-6xl">Transparent pricing for AI builders</h1>
 <p class="mx-auto mt-5 max-w-2xl text-lg text-pretty text-slate-400">Independent, dated prices for AI app builders, website builders, voice agents, automation, AI voices, AI video and AI presentations. See what you would really pay before you pick a tool.</p>
</section>

<section id="calculator" aria-labelledby="calc-h" class="mx-auto max-w-4xl scroll-mt-16 {PANEL} p-6 shadow-[0_0_60px_-20px_rgba(99,102,241,0.45)] sm:p-8">
 <h2 id="calc-h" class="text-xl font-semibold text-white">Quick cost calculator</h2>
 <div role="group" aria-label="Category" class="mt-5 grid grid-cols-2 gap-1 rounded-lg border border-slate-700 bg-slate-950/60 p-1 text-sm sm:grid-cols-3">{cat_tabs}</div>
 <div role="group" aria-label="Tool" id="w-tools" class="mt-2 grid grid-cols-1 gap-1 rounded-lg border border-slate-700 bg-slate-950/60 p-1 text-sm data-[n=2]:grid-cols-2 data-[n=4]:grid-cols-2 sm:flex">{tabs}</div>
 <div class="mt-8 grid gap-8 md:grid-cols-[1fr_auto] md:items-end">
  <div id="w-in">
   <div class="flex items-baseline justify-between gap-3">
    <label for="w-range" id="w-label" class="text-sm text-slate-400"></label>
    <input id="w-need" type="number" min="0" inputmode="numeric" aria-labelledby="w-label" class="w-28 {NUM}">
   </div>
   <input id="w-range" type="range" min="0" class="mt-4 w-full accent-indigo-500">
  </div>
  <div aria-live="polite" class="md:min-w-64 md:text-right">
   <p class="text-sm text-slate-400">Estimated monthly cost</p>
   <p id="w-price" class="mt-1 text-4xl font-semibold tracking-tight text-white tabular-nums sm:text-5xl"></p>
   <p id="w-plan" class="mt-2 text-sm text-slate-400"></p>
  </div>
 </div>
 <p class="mt-6 text-xs text-slate-500"><span id="w-note"></span> Each tool counts usage its own way, so a credit on one is not a credit on another. <a id="w-link" class="{LINK}" href="#">See the full breakdown</a>.</p>
</section>

<section aria-labelledby="cat-h" class="mt-16">
 <h2 id="cat-h" class="{H2}">Pick a category</h2>
 <div class="mt-10 grid gap-5 md:grid-cols-2 lg:grid-cols-3">{cards}</div>
</section>

<section class="mx-auto mt-16 max-w-3xl {PANEL} p-6 text-sm text-slate-400">
 <p><span class="font-medium text-slate-200">How we get these numbers.</span> Every price on this site is copied from the vendor's official pricing page, with the date we checked it. A script reads those pages every day and flags any change, and a person updates the numbers after checking (<a class="{LINK}" href="/price-changes/">every price change we have found</a>). We are not paid by any company listed. <a class="{LINK}" href="/about/">More about this site</a>.</p>
</section>
<script>
const W={json.dumps(widget)},CATS={json.dumps(cats)},K=document.querySelectorAll('[data-cat]'),T=document.querySelectorAll('[data-tool]'),R=document.getElementById('w-range'),N=document.getElementById('w-need'),$=id=>document.getElementById(id);
let cur='base44';
const fmt=n=>W[cur].cur+Math.round(n).toLocaleString('en-US');
function run(){{const w=W[cur],n=Math.max(0,+N.value||0);
 if(w.kind==='plan'){{$('w-price').textContent=w.price;$('w-plan').textContent=w.plan;}}
 else if(w.kind==='usage'){{const lo=n*w.low,hi=n*w.high;$('w-price').textContent=fmt(lo)+(Math.round(hi)>Math.round(lo)?' to '+fmt(hi):'');
  $('w-plan').textContent=w.typical?(w.typical_label+': '+fmt(n*w.typical)+' a month.'):'Pay as you go, no monthly package.';}}
 else{{const o=w.over,c=p=>p.credits>=n||p.name in o.per_unit?Math.round((p.monthly+Math.max(0,n-p.credits)*(o.per_unit[p.name]||0))*100)/100:Infinity,
  f=o?[...w.options].sort((a,b)=>c(a)-c(b))[0]:w.options.filter(o=>o.credits>=n).sort((a,b)=>a.monthly-b.monthly)[0],x=o?Math.max(0,n-f.credits):0,
  m=v=>w.cur+v.toLocaleString('en-US',{{minimumFractionDigits:v%1?2:0,maximumFractionDigits:2}});
  $('w-price').textContent=f?m(x?c(f):f.monthly):'Custom';
  $('w-plan').textContent=x?f.label+' '+m(f.monthly)+' + '+x.toLocaleString('en-US')+' '+o.label+(x>1&&!o.label.endsWith('s')?'s':'')+' × '+w.cur+o.per_unit[f.name]+' = '+m(c(f))+'/mo.':f?(f.label+', '+w.billed+'.'):'Above the largest public plan.';}}}}
function pick(k){{cur=k;const w=W[k];T.forEach(t=>t.setAttribute('aria-pressed',t.dataset.tool===k));
 $('w-in').hidden=w.kind==='plan';$('w-label').textContent=w.label;R.max=w.max;R.step=w.step;N.value=R.value=w.start;$('w-note').textContent=w.note;$('w-link').href=w.href;run();}}
function cat(c){{K.forEach(b=>b.setAttribute('aria-pressed',b.dataset.cat===c));T.forEach(t=>t.hidden=!CATS[c].includes(t.dataset.tool));$('w-tools').dataset.n=CATS[c].length;pick(CATS[c][0]);}}
K.forEach(b=>b.onclick=()=>cat(b.dataset.cat));T.forEach(t=>t.onclick=()=>pick(t.dataset.tool));R.oninput=()=>{{N.value=R.value;run();}};N.oninput=()=>{{R.value=Math.min(+N.value||0,+R.max);run();}};cat(Object.keys(CATS)[0]);
</script>"""
    return page("AI Stack Prices: The Cost and Pricing Hub for AI Builders",
                "Independent pricing for AI app and website builders, voice agents, automation, AI voice, video and presentation tools, copied from official pricing pages.",
                "/", body)


def start_price(d):
    if d["kind"] == "usage":
        return f"from ${d['per_min_low']:.2f}/min"
    return f"from {d.get('currency', '$')}{money(min(p['monthly'] for p in calc_options(d) or d['plans'] if p.get('monthly')))}/mo"


def widget_data(d):
    base = {"href": f"/{d['slug']}/", "cur": d.get("currency", "$")}
    if d["kind"] == "usage":
        return {**base, "kind": "usage", "label": "Call minutes per month", "max": 20000, "step": 100, "start": 1000,
                "low": d["per_min_low"], "high": d["per_min_high"], "typical": d.get("per_min_typical"),
                "typical_label": d.get("typical_label", ""), "note": f"Range from {d['tool']}'s published per-minute prices."}
    if d.get("calculator") is False:  # no usage unit to slide: show the cheapest paid plan's price as published
        p = min((p for p in d["plans"] if p.get("monthly")), key=lambda p: p["monthly"])
        y = f", or {base['cur']}{money(p['yearly'])} billed yearly." if "yearly" in p else ", billed monthly."
        return {**base, "kind": "plan", "label": "", "max": 0, "step": 1, "start": 0,
                "price": f"{base['cur']}{money(p['monthly'])}/mo", "plan": f"{p['name']} plan{y}",
                "note": f"{d['tool']} publishes no usage limit per plan, so this is its cheapest paid plan as listed."}
    opts = calc_options(d)
    return {**base, "kind": "credits", "label": d["calc_label"], "max": max(o["credits"] for o in opts),
            "step": 5 if max(o["credits"] for o in opts) <= 2000 else 50, "start": 150,
            "options": [{"name": o["name"], "label": o["name"] if "tiers" in d else o["name"] + " plan", "credits": o["credits"], "monthly": o["monthly"]} for o in opts],
            "over": d.get("overage"),
            "billed": "billed yearly" if d.get("yearly_only") else "billed monthly",
            "note": (f"Cheapest {d['tool']} option on monthly billing, counting extra usage above a plan at that plan's own published rate."
                     if "overage" in d else f"Cheapest {d['tool']} plan that covers this, on {'yearly' if d.get('yearly_only') else 'monthly'} billing.")}


def per_minute_page(d):
    """Cost of one minute of audio on every plan, from each plan's price and credits and the vendor's own characters-per-minute estimate."""
    pm, tool, cur = d["per_minute"], e(d["tool"]), d.get("currency", "$")
    owner = poss(d["tool"])
    and_list = lambda xs: xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]
    cpm = pm["chars_per_min"]
    paid = [p for p in calc_options(d) if p.get("monthly")]
    free = next((p for p in calc_options(d) if p.get("monthly") == 0), None)
    per = lambda price, p: price / (p["credits"] / cpm)
    rate = lambda v: f"{cur}{v:.3f}"[:-1] if f"{v:.3f}".endswith("0") else f"{cur}{v:.3f}"  # $0.20, $0.182: at least cents, a 3rd decimal only when it is not 0
    head = ["Plan", "Audio a month", "Monthly billing", "Yearly billing", "Extra minute"]
    def row(p):
        mins = f"about {p['credits'] // cpm:,} min"
        if p.get("monthly"):
            mo = f"{cur}{money(p['monthly'])}/mo = {rate(per(p['monthly'], p))} a minute"
            yr = f"{cur}{money(p['annual_per_month'])}/mo = {rate(per(p['annual_per_month'], p))} a minute"
        else:
            mo, yr = f"{cur}0, no commercial license listed", f"{cur}0"
        ex = pm["extra_per_min"].get(p["name"])
        cells = [mins, mo, yr, f"about {rate(ex)}" if ex else "Not listed"]
        return (f'<tr class="border-t border-slate-800 max-sm:block max-sm:py-3"><th scope="row" class="{TH} max-sm:block max-sm:py-1 max-sm:font-medium max-sm:text-white">{e(p["name"])}</th>'
                + "".join(f'<td class="py-3 pr-4 align-top text-slate-300 tabular-nums max-sm:block max-sm:py-1"><span class="text-slate-500 sm:hidden">{h}: </span>{e(c)}</td>'
                          for h, c in zip(head[1:], cells)) + "</tr>")
    rows = "".join(row(p) for p in ([free] if free else []) + paid)
    jobs = [("A 10-minute video voiceover", 10), ("A 30-minute podcast episode", 30), ("Two hours of course narration", 120),
            ("A 10-hour audiobook", 600), ("A 30-hour audiobook", 1800)]
    def job(label, mins):
        need = mins * cpm
        m, y = cheapest(paid, need, False), cheapest(paid, need, True)
        txt = ("More than the largest public plan" if not m else
               f"{m['name']}: {cur}{money(m['monthly'])}/mo, or {cur}{money(y['annual_per_month'])}/mo billed yearly"
               + ("" if y["name"] == m["name"] else f" on {y['name']}"))
        return (f'<tr class="border-t border-slate-800 max-sm:block max-sm:py-3"><th scope="row" class="{TH} max-sm:block max-sm:py-1 max-sm:font-medium max-sm:text-white sm:w-2/5">{e(label)} '
                f'<span class="text-slate-500">({mins:,} min)</span></th><td class="py-3 align-top text-slate-300 tabular-nums max-sm:block max-sm:py-1">{e(txt)}</td></tr>')
    job_rows = "".join(job(*j) for j in jobs)
    lo_m, hi_m = max(paid, key=lambda p: per(p["monthly"], p)), min(paid, key=lambda p: per(p["monthly"], p))
    lo_y = min(paid, key=lambda p: per(p["annual_per_month"], p))
    at = lambda v, key: and_list([p["name"] for p in paid if rate(per(p[key], p)) == rate(v)])  # every plan that rounds to this rate
    by_rate = {}
    for k, v in pm["extra_per_min"].items():
        by_rate.setdefault(rate(v), []).append(k)
    extras = ", ".join(f"{r} on {and_list(ks)}" for r, ks in by_rate.items())
    faq = [
        (f"How much does {d['tool']} cost per minute?",
         f"On monthly billing, from {rate(per(lo_m['monthly'], lo_m))} a minute on {at(per(lo_m['monthly'], lo_m), 'monthly')} down to {rate(per(hi_m['monthly'], hi_m))} on {at(per(hi_m['monthly'], hi_m), 'monthly')}. "
         f"With yearly billing it goes down to {rate(per(lo_y['annual_per_month'], lo_y))} a minute on {at(per(lo_y['annual_per_month'], lo_y), 'annual_per_month')}. "
         f"We divide each plan's price by its credits, at {owner} own estimate of about {cpm:,} characters per minute of audio."),
        ("What does an extra minute cost?",
         f"{d['tool']} lists an approximate price for each extra minute of text to speech: about {extras}. It calls these approximate, so our numbers above only use the minutes included in each plan."),
        (f"How many minutes of audio does each {d['tool']} plan include?",
         " ".join(f"{p['name']}: about {p['credits'] // cpm:,} minutes." for p in ([free] if free else []) + paid)),
    ]
    faq_html, schema = faq_block(faq)
    calc_data = json.dumps([{"name": p["name"], "mins": p["credits"] // cpm, "monthly": p["monthly"], "yearly": p["annual_per_month"]} for p in paid])
    top = max(p["credits"] for p in paid) // cpm
    body = hero(fmt_date(d["checked"]), f"{d['tool']} cost per minute", "text-4xl sm:text-5xl lg:text-6xl",
                f"What one minute of {tool} text to speech costs on every plan, and the cheapest plan for the audio you need to make.") + f"""

<section aria-labelledby="calc-h" class="mx-auto max-w-4xl {PANEL} p-6 shadow-[0_0_60px_-20px_rgba(99,102,241,0.45)] sm:p-8">
 <h2 id="calc-h" class="text-xl font-semibold text-white">Minutes to price</h2>
 <div class="mt-8 grid gap-8 md:grid-cols-[1fr_auto] md:items-end">
  <div>
   <div class="flex items-baseline justify-between gap-3">
    <label for="range" class="text-sm text-slate-400">Minutes of audio you need each month</label>
    <input id="need" type="number" min="0" inputmode="numeric" value="120" aria-label="Minutes of audio each month" class="w-24 {NUM}">
   </div>
   <input id="range" type="range" min="0" max="{top}" step="10" value="120" class="mt-4 w-full accent-indigo-500">
   <div class="mt-1 flex justify-between text-xs text-slate-500 tabular-nums"><span>0</span><span>{top:,}</span></div>
  </div>
  <div aria-live="polite" class="md:min-w-56 md:text-right">
   <p class="text-sm text-slate-400">Cheapest paid plan</p>
   <p id="price" class="mt-1 text-5xl font-semibold tracking-tight text-white tabular-nums"></p>
   <p id="plan" class="mt-2 text-sm text-slate-400"></p>
  </div>
 </div>
 <p class="mt-6 text-xs text-slate-500">Minutes are {e(owner)} own estimate of about {cpm:,} characters per minute, at 1 credit per character on the highest quality models. Paid plans only, since Free does not list a commercial license.</p>
</section>

<section aria-labelledby="pm-h" class="mx-auto mt-16 max-w-4xl {PANEL} p-6 sm:p-8">
 <h2 id="pm-h" class="text-xl font-semibold text-white">Per-minute cost by plan</h2>
 <table class="mt-4 {TABLE}">
  <thead class="text-xs text-slate-500 max-sm:hidden"><tr>{"".join(f'<th scope="col" class="py-2 pr-4 font-normal">{h}</th>' for h in head)}</tr></thead>
  <tbody>{rows}</tbody>
 </table>
</section>

<section aria-labelledby="jobs-h" class="mx-auto mt-10 max-w-4xl {PANEL} p-6 sm:p-8">
 <h2 id="jobs-h" class="text-xl font-semibold text-white">Cost of common jobs</h2>
 <table class="mt-4 {TABLE}"><tbody>{job_rows}</tbody></table>
 <p class="mt-6 text-sm"><a class="{LINK}" href="/{d['slug']}/">All {tool} plans and what each one includes</a></p>
</section>
{faq_html}
{page_end([d])}

<script>
const P={calc_data},R=document.getElementById('range'),N=document.getElementById('need'),C={json.dumps(cur)};
const $=v=>C+v.toLocaleString('en-US',{{minimumFractionDigits:v%1?2:0,maximumFractionDigits:2}});
function run(){{const n=Math.max(0,+N.value||0),m=P.filter(p=>p.mins>=n).sort((a,b)=>a.monthly-b.monthly)[0],y=P.filter(p=>p.mins>=n).sort((a,b)=>a.yearly-b.yearly)[0];
document.getElementById('price').textContent=m?$(m.monthly)+'/mo':'Custom';
document.getElementById('plan').textContent=m?m.name+' plan, about '+m.mins.toLocaleString('en-US')+' minutes, billed monthly. Yearly: '+$(y.yearly)+'/mo on '+y.name+'.':'Above the largest plan. Ask {tool} sales for a quote.';}}
R.oninput=()=>{{N.value=R.value;run();}};N.oninput=()=>{{R.value=Math.min(+N.value||0,{top});run();}};run();
</script>"""
    title = f"{d['tool']} Cost per Minute {d['checked'][:4]}: Every Plan Worked Out"
    desc = (f"{d['tool']} costs {rate(per(hi_m['monthly'], hi_m))} to {rate(per(lo_m['monthly'], lo_m))} per minute of audio on monthly billing, "
            f"checked {fmt_date(d['checked'])}, with the cheapest plan for your audio.")
    return page(title, desc, f"/{pm['slug']}/", body, schema)


def free_page(d):
    """'Is <tool> free?': the free plan next to the cheapest paid plan, so the answer comes with what paying adds.
    Facts that are not prices live in data free_page as text; {placeholders} in it are filled from the plan prices."""
    fp, tool, cur = d["free_page"], e(d["tool"]), d.get("currency", "$")
    credits = lambda p: p.get("credits") or next(t["credits"] for t in d.get("tiers", []) if t["name"].startswith(p["name"] + ","))
    free = next(p for p in d["plans"] if p.get("monthly") == 0 or p.get("price") == f"{cur}0")
    paid = next(p for p in d["plans"] if p["name"] == fp["paid"])
    if "price_rows" in fp:  # usage tools (Vapi) have no credit plans, so the data gives the price rows as text
        v = dict(tool=d["tool"], owner=poss(d["tool"]), paid=paid["name"], cur=cur)
        rows = [[c.format(**v) for c in r] for r in fp["price_rows"] + fp["rows"]]
    else:
        per_min = d["per_minute"]["chars_per_min"] if "per_minute" in d else fp.get("credits_per_min", 1)
        first = fp.get("first_month")  # intro price shown on the official page, if any
        paid_price = (f"{cur}{money(paid['monthly'])}/mo" + (f" ({cur}{money(first)} first month)" if first else "")
                      + (f", or {cur}{money(paid['annual_per_month'])}/mo billed yearly" if paid.get("annual_per_month") else ", monthly billing only"))
        v = dict(tool=d["tool"], owner=poss(d["tool"]), paid=paid["name"], paid_price=paid_price, cur=cur,
                 free_credits=f"{credits(free):,}", paid_credits=f"{credits(paid):,}",
                 free_min=f"{credits(free) // per_min:,}", paid_min=f"{credits(paid) // per_min:,}",
                 **{f"{p['name'].lower()}_yearly": money(p["annual_per_month"]) for p in d["plans"] if p.get("annual_per_month")},
                 **{f"{p['name'].lower()}_credits": f"{credits(p):,}" for p in d["plans"] if p.get("monthly")})
        rows = [["Price", f"{cur}0", paid_price], ["Credits a month", v["free_credits"], v["paid_credits"]],
                *[[c.format(**v) for c in r] for r in fp["rows"]]]
    if "per_minute" in d:
        extra = d["per_minute"]["extra_per_min"]
        rows.append(["Extra minute of text to speech", f"About {cur}{extra[free['name']]:.2f}", f"About {cur}{extra[paid['name']]:.2f}"])
    head = ["", free["name"], paid["name"]]
    trs = "".join(f'<tr class="border-t border-slate-800 max-sm:block max-sm:py-3"><th scope="row" class="{TH} max-sm:block max-sm:py-1 max-sm:font-medium max-sm:text-white">{e(r[0])}</th>'
                  + "".join(f'<td class="py-3 pr-4 align-top text-slate-300 tabular-nums max-sm:block max-sm:py-1"><span class="text-slate-500 sm:hidden">{h}: </span>{e(c)}</td>'
                            for h, c in zip(head[1:], r[1:])) + "</tr>" for r in rows)
    answer = fp["answer"].format(**v)
    faq = [(q.format(**v), x.format(**v)) for q, x in fp["faq"]]
    faq_html, schema = faq_block(faq)
    body = hero(fmt_date(d["checked"]), f"Is {d['tool']} free?", "text-3xl min-[400px]:text-4xl sm:text-5xl lg:text-6xl",
                fp.get("lede", f"What the {tool} Free plan includes, what it leaves out, and what the cheapest paid plan adds.")) + f"""

<section aria-labelledby="ans-h" class="mx-auto max-w-4xl {PANEL} p-6 shadow-[0_0_60px_-20px_rgba(99,102,241,0.45)] sm:p-8">
 <h2 id="ans-h" class="text-xl font-semibold text-white">The short answer</h2>
 <p class="mt-4 leading-relaxed text-slate-300">{e(answer)}</p>
</section>

<section aria-labelledby="fp-h" class="mx-auto mt-10 max-w-4xl {PANEL} p-6 sm:p-8">
 <h2 id="fp-h" class="text-xl font-semibold text-white">{e(free["name"])} vs {e(paid["name"])}</h2>
 <table class="mt-4 {TABLE}">
  <thead class="text-xs text-slate-500 max-sm:hidden"><tr>{"".join(f'<th scope="col" class="py-2 pr-4 font-normal">{h}</th>' for h in head)}</tr></thead>
  <tbody>{trs}</tbody>
 </table>
 <p class="mt-6 text-sm"><a class="{LINK}" href="/{d['slug']}/">All {tool} plans and what each one includes</a></p>{f'''
 <p class="mt-2 text-sm"><a class="{LINK}" href="/{d['per_minute']['slug']}/">{tool} cost per minute on every plan</a></p>''' if "per_minute" in d else ""}
</section>
{faq_html}
{page_end([d])}"""
    title = f"Is {d['tool']} Free? {fp.get('title', 'What the Free Plan Includes')} ({d['checked'][:4]})"
    desc = fp["desc"].format(**v) + f" Free vs {paid['name']}, checked {fmt_date(d['checked'])}."
    return page(title, desc, f"/{fp['slug']}/", body, schema)


def answer_page(d, ap):
    """A page that answers one search (e.g. "ElevenLabs API cost"): short answer, tables, FAQ.
    Text lives in data answer_pages; {placeholders} are filled from the plan prices so they never drift."""
    tool, cur = e(d["tool"]), d.get("currency", "$")
    v = dict(tool=d["tool"], owner=poss(d["tool"]), cur=cur)
    for p in d["plans"]:
        n = p["name"].lower().replace(" ", "_")
        if "monthly" in p:
            v[f"{n}_monthly"] = money(p["monthly"])
        if "annual_per_month" in p:
            v.update({f"{n}_yearly": money(p["annual_per_month"]), f"{n}_year": money(p["annual_per_month"] * 12)})
    f = lambda s: s.format(**v)
    def table(i, t):
        trs = "".join(f'<tr class="border-t border-slate-800 max-sm:block max-sm:py-3"><th scope="row" class="{TH} max-sm:block max-sm:py-1 max-sm:font-medium max-sm:text-white">{e(f(r[0]))}</th>'
                      + "".join(f'<td class="py-3 pr-4 align-top text-slate-300 tabular-nums max-sm:block max-sm:py-1"><span class="text-slate-500 sm:hidden">{e(h)}: </span>{e(f(c))}</td>'
                                for h, c in zip(t["head"][1:], r[1:])) + "</tr>" for r in t["rows"])
        note = f'\n <p class="mt-4 text-xs text-slate-500">{e(f(t["note"]))}</p>' if "note" in t else ""
        return f"""
<section aria-labelledby="t{i}-h" class="mx-auto mt-10 max-w-4xl {PANEL} p-6 sm:p-8">
 <h2 id="t{i}-h" class="text-xl font-semibold text-white">{e(f(t["title"]))}</h2>
 <table class="mt-4 {TABLE}">
  <thead class="text-xs text-slate-500 max-sm:hidden"><tr>{"".join(f'<th scope="col" class="py-2 pr-4 font-normal">{e(h)}</th>' for h in t["head"])}</tr></thead>
  <tbody>{trs}</tbody>
 </table>{note}
</section>"""
    faq_html, schema = faq_block([(f(q), f(x)) for q, x in ap["faq"]])
    body = hero(fmt_date(ap.get("checked", d["checked"])), f(ap["h1"]), "text-3xl min-[400px]:text-4xl sm:text-5xl lg:text-6xl", e(f(ap["lede"]))) + f"""

<section aria-labelledby="ans-h" class="mx-auto max-w-4xl {PANEL} p-6 shadow-[0_0_60px_-20px_rgba(99,102,241,0.45)] sm:p-8">
 <h2 id="ans-h" class="text-xl font-semibold text-white">The short answer</h2>
 <p class="mt-4 leading-relaxed text-slate-300">{e(f(ap["answer"]))}</p>
</section>
{"".join(table(i, t) for i, t in enumerate(ap["tables"]))}
<p class="mt-6 text-center text-sm"><a class="{LINK}" href="/{d['slug']}/">All {tool} plans and what each one includes</a></p>
{faq_html}
{page_end([d])}"""
    return page(f(ap["title"]), f(ap["desc"]), f"/{ap['slug']}/", body, schema)


def price_changes_page(changes, tools):
    """Every price change the daily check found, newest first, each checked by hand against the official page."""
    items = "".join(f"""<li class="{PANEL} p-6">
  <p class="text-xs text-slate-500">Spotted {fmt_date(c['date'])}</p>
  <h2 class="mt-1 text-lg font-semibold text-white"><a class="hover:text-indigo-300" href="/{tools[c['tool']]['slug']}/">{e(tools[c['tool']]['tool'])}</a></h2>
  <p class="mt-2 text-slate-300">{e(c['what'])}</p>
  <p class="mt-3 text-sm"><a class="{LINK}" href="{e(tools[c['tool']]['source_url'])}">Official pricing page</a></p>
 </li>""" for c in sorted(changes, key=lambda c: c["date"], reverse=True))
    latest = fmt_date(max(d["checked"] for d in tools.values()))
    body = hero(latest, "AI tool price changes", "text-4xl sm:text-5xl lg:text-6xl",
                "Every price change we have found on the official pricing pages of the tools on this site, newest first. "
                "A script reads those pages every day, and a person checks each change before it goes on this list.") + f"""
<ol class="mx-auto max-w-3xl space-y-4">{items}</ol>
<p class="mx-auto mt-8 max-w-3xl text-center text-sm text-slate-500">Only changes to prices, plans or what a plan includes are listed. Page redesigns and banners are not.</p>"""
    return page(f"AI Tool Price Changes {max(c['date'] for c in changes)[:4]}: Every Change We Found",
                f"Dated log of price changes on the official pricing pages of AI tools, checked by hand. Latest: {fmt_date(max(c['date'] for c in changes))}.",
                "/price-changes/", body)


def text_page(title, desc, path, updated, sections):
    """Plain text page (privacy, terms): a heading per section, paragraphs as given."""
    secs = "".join(f'<h2 class="mt-10 text-xl font-semibold text-white">{e(h)}</h2>'
                   + "".join(f'<p class="mt-4 leading-relaxed text-slate-300">{t}</p>' for t in ps) for h, ps in sections)
    body = f"""
<section class="mx-auto max-w-2xl pt-12 sm:pt-20">
 <h1 class="{H1} text-4xl sm:text-5xl">{e(title)}</h1>
 <p class="mt-4 text-sm text-slate-400">Last updated {fmt_date(updated)}</p>
 {secs}
</section>"""
    return page(f"{title} | AI Stack Prices", desc, path, body)


def about_page(tools):
    rows = "".join(f'<li><a class="{LINK}" href="{e(d["source_url"])}">{e(d["tool"])}</a>, checked {fmt_date(d["checked"])}</li>' for d in tools.values())
    body = f"""
<section class="mx-auto max-w-3xl pt-12 sm:pt-20">
 <h1 class="{H1} text-4xl sm:text-5xl">About AI Stack Prices</h1>
 <div class="mt-8 space-y-5 text-lg leading-relaxed text-slate-300">
  <p>AI Stack Prices shows what AI app builders, website builders, voice-agent platforms, automation tools, AI voice (text to speech), AI video and AI presentation tools really cost, so you can compare them before you sign up.</p>
  <p>Every price is copied by hand from the vendor's official pricing page, with the date we checked it. Our calculators only use those published numbers. Where a vendor publishes a range or leaves something out, we say so instead of guessing.</p>
  <p>A script reads each official pricing page every day and flags any change. A person checks the change and then updates this site. Every change we have found is listed on our <a class="{LINK}" href="/price-changes/">price changes</a> page.</p>
  <p>We are independent and not affiliated with any company listed. If we join a company's affiliate program, links to it will say so next to the link. That never changes the prices we show.</p>
 </div>
 <h2 class="mt-12 text-xl font-semibold text-white">Sources</h2>
 <ul class="mt-4 space-y-2 text-slate-400">{rows}</ul>
</section>"""
    return page("About AI Stack Prices", "How AI Stack Prices collects, dates and checks the AI tool prices it publishes.", "/about/", body)


WEB3FORMS_KEY = "7736e9fb-e54c-4060-8401-e783c4ea923e"  # Web3Forms access key; while empty the contact form renders disabled with a mailto fallback
MAIL = "hello@aistackprices.com"
LEGAL_DATE = "2026-11-15"
PRIVACY = [
    ("Who runs this site", [f'AI Stack Prices (aistackprices.com) is an independent site that lists AI tool prices. Contact: <a class="{LINK}" href="mailto:{MAIL}">{MAIL}</a>.']),
    ("What we collect", [
        "We do not use accounts, ads or tracking cookies.",
        "Visitor statistics come from Cloudflare Web Analytics, which counts page views without cookies and without identifying you.",
        "If you use the contact form, the name, email address and message you enter are sent to us through Web3Forms so that we can reply. We use them only to answer you.",
        "If you email us, we keep the email to answer you."]),
    ("Affiliate links", ["Some links to tools are affiliate links. When you click one you leave our site, and the tool's own website and its privacy policy apply, including any cookies it sets to record the referral."]),
    ("Services we use", ["Cloudflare (hosting and analytics), Web3Forms (contact form) and Google Gmail (our email). They process data on our behalf only to provide these services."]),
    ("Our Google app", ["We use a private Google API app, AI Stack Prices Mail, only to send email from our own address, hello@aistackprices.com. It accesses only our own Gmail account, never a visitor's account, and the data it handles is not shared with anyone or used for anything else. Its use of data from Google APIs follows the Google API Services User Data Policy, including the Limited Use requirements."]),
    ("Your rights", [f'You can ask us what data we hold about you, and ask us to correct or delete it, by writing to <a class="{LINK}" href="mailto:{MAIL}">{MAIL}</a>.']),
]
TERMS = [
    ("About the prices", ["Prices are copied from each tool's official pricing page and dated. They can change at any time, so always check the official page before you buy. We are not responsible for differences between our pages and the official pages."]),
    ("Affiliate links", ["Some links are affiliate links. If you buy through them we may earn a commission, at no extra cost to you. This never changes the prices we show."]),
    ("No warranty", ["The site is provided as it is, for information only. It is not financial or legal advice."]),
    ("Contact", [f'Questions about these terms: <a class="{LINK}" href="mailto:{MAIL}">{MAIL}</a>.']),
]

FIELD = ("mt-2 block w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2.5 text-white placeholder:text-slate-500 "
         "focus:border-indigo-400 focus:outline-2 focus:outline-indigo-400 disabled:cursor-not-allowed disabled:opacity-60")


def contact_page():
    live = bool(WEB3FORMS_KEY)
    mail = f'<a class="{LINK}" href="mailto:{MAIL}">{MAIL}</a>'
    off = "" if live else (f'<p class="mb-6 rounded-lg border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-sm text-amber-200">'
                           f'The form is not switched on yet. Please email us at {mail} instead.</p>')
    script = "" if not live else f"""
<script>
const F=document.getElementById('contact-form'),S=document.getElementById('form-status');
F.onsubmit=async ev=>{{ev.preventDefault();const b=F.querySelector('button[type=submit]');b.disabled=true;S.className='mt-4 text-sm text-slate-400';S.textContent='Sending...';
 try{{const r=await fetch(F.action,{{method:'POST',headers:{{'Content-Type':'application/json',Accept:'application/json'}},body:JSON.stringify(Object.fromEntries(new FormData(F)))}});
  const j=await r.json();if(!r.ok||!j.success)throw 0;F.reset();S.className='mt-4 text-sm text-emerald-300';S.textContent='Thanks, your message was sent. We usually reply within a few days.';}}
 catch(_){{S.className='mt-4 text-sm text-rose-300';S.innerHTML='Sorry, your message could not be sent. Please email us at <a class="underline" href="mailto:{MAIL}">{MAIL}</a>.';}}
 b.disabled=false;}};
</script>"""
    body = f"""
<section class="mx-auto max-w-xl pt-12 sm:pt-20">
 <h1 class="{H1} text-4xl sm:text-5xl">Contact</h1>
 <p class="mt-6 text-lg leading-relaxed text-slate-300">Send us questions, price corrections or partnership requests. If a price looks wrong, include the link to our page and we will fix it after checking the official pricing page.</p>
 <div class="mt-8 {PANEL} p-6 sm:p-8">{off}
  <form id="contact-form" action="https://api.web3forms.com/submit" method="POST">
   <fieldset{"" if live else " disabled"} class="space-y-5">
    <legend class="sr-only">Send a message</legend>
    <input type="hidden" name="access_key" value="{e(WEB3FORMS_KEY)}">
    <input type="hidden" name="subject" value="New message from aistackprices.com">
    <input type="checkbox" name="botcheck" class="hidden" tabindex="-1" autocomplete="off">
    <div><label for="c-name" class="text-sm font-medium text-slate-200">Name</label>
     <input id="c-name" name="name" type="text" required autocomplete="name" class="{FIELD}"></div>
    <div><label for="c-email" class="text-sm font-medium text-slate-200">Email</label>
     <input id="c-email" name="email" type="email" required autocomplete="email" class="{FIELD}"></div>
    <div><label for="c-message" class="text-sm font-medium text-slate-200">Message</label>
     <textarea id="c-message" name="message" rows="6" required class="{FIELD}"></textarea></div>
    <button type="submit" class="{CTA} w-full disabled:cursor-not-allowed disabled:opacity-60 sm:w-auto">Send message</button>
   </fieldset>
  </form>
  <p id="form-status" role="status" aria-live="polite" class="mt-4 text-sm"></p>
 </div>
 <p class="mt-6 text-sm text-slate-400">You can also email us at {mail}. Read our <a class="{LINK}" href="/privacy/">privacy policy</a> and <a class="{LINK}" href="/terms/">terms of use</a>.</p>
</section>{script}"""
    return page("Contact AI Stack Prices", "Questions, price corrections or partnership requests for AI Stack Prices.", "/contact/", body)


def main():
    if DIST.exists():
        shutil.rmtree(DIST)
    shutil.copytree(ROOT / "static", DIST)
    out = {}  # url path -> (html, lastmod)
    tools = {}
    for f in sorted((ROOT / "data").glob("*.json")):
        if f.stem in ("compare", "price-changes", "x-posts"):
            continue
        d = json.loads(f.read_text())
        self_check(d)
        tools[f.stem] = d
    a_cls = "hover:text-white focus-visible:outline-2 focus-visible:outline-indigo-400 rounded"
    CHROME.update(
        nav="".join(f'<a class="{a_cls}" href="{h}">{t}</a>' for t, h in
                    [("App Builders", "/#app-builders"), ("Website Builders", "/#website-builders"), ("Voice Agents", "/#voice-agents"), ("Automation", "/#automation"), ("AI Voices", "/#ai-voices"), ("AI Video", "/#ai-video"), ("Cost Calculators", "/#calculator"), ("About", "/about/"), ("Contact", "/contact/")]),
        nav_desk=categories_menu(tools, a_cls) + "".join(f'<a class="{a_cls}" href="{h}">{t}</a>' for t, h in
                    [("Cost Calculators", "/#calculator"), ("About", "/about/"), ("Contact", "/contact/")]),
        css_v=hashlib.sha256((ROOT / "static" / "site.css").read_bytes()).hexdigest()[:10])
    pairs = json.loads((ROOT / "data" / "compare.json").read_text())
    for c in pairs:
        c.setdefault("tools", [c.get("a"), c.get("b")])
    COMPARES[:] = pairs
    for c in sorted(pairs, key=lambda c: -len(c["tools"])):  # each tool page links to its widest comparison
        for k in c["tools"]:
            tools[k].setdefault("compare_with", (c["slug"], " vs ".join(tools[x]["tool"] for x in c["tools"])))
    for k, d in tools.items():
        d["related"] = [(c["slug"], "Compare " + " vs ".join(tools[x]["tool"] for x in c["tools"])) for c in pairs
                        if k in c["tools"] and c["slug"] != d["compare_with"][0]] if d.get("compare_with") else []
        if not d.get("affiliate_url"):  # visitors who came for a tool we can't link to: show the in-category tools we can
            peers = next((ks for _, _, _, ks, _ in CATEGORIES if k in ks), [])
            d["related"] += [(tools[x]["slug"], f"{tools[x]['tool']} pricing") for x in peers if x != k and tools[x].get("affiliate_url")]
    for d in tools.values():
        out[f"/{d['slug']}/"] = ((credits_page if d["kind"] == "credits" else usage_page)(d), d["checked"])
        if "per_minute" in d:
            out[f"/{d['per_minute']['slug']}/"] = (per_minute_page(d), d["checked"])
        if "free_page" in d:
            out[f"/{d['free_page']['slug']}/"] = (free_page(d), d["checked"])
        for ap in d.get("answer_pages", []):
            out[f"/{ap['slug']}/"] = (answer_page(d, ap), ap.get("checked", d["checked"]))  # own date when checked on another day than the plans
    changes = json.loads((ROOT / "data" / "price-changes.json").read_text())
    out["/price-changes/"] = (price_changes_page(changes, tools), max(c["date"] for c in changes))
    comps = []
    for c in pairs:
        ds = [tools[k] for k in c["tools"]]
        comps.append((c, ds))
        out[f"/{c['slug']}/"] = (compare_page(c, ds), max(d["checked"] for d in ds))
    out["/"] = (home_page(tools), max(d["checked"] for d in tools.values()))
    out["/about/"] = (about_page(tools), max(d["checked"] for d in tools.values()))
    out["/contact/"] = (contact_page(), max(d["checked"] for d in tools.values()))
    out["/privacy/"] = (text_page("Privacy Policy", "How AI Stack Prices handles visitor data: no tracking cookies, cookieless analytics, and contact form messages used only to reply.", "/privacy/", LEGAL_DATE, PRIVACY), LEGAL_DATE)
    out["/terms/"] = (text_page("Terms of Use", "Terms of use for AI Stack Prices: prices are copied from official pages and may change; some links are affiliate links.", "/terms/", LEGAL_DATE, TERMS), LEGAL_DATE)
    for path, (doc, _) in out.items():
        target = DIST / path.strip("/") / "index.html"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(doc)
    urls = "".join(f"<url><loc>{SITE}{p}</loc><lastmod>{m}</lastmod></url>" for p, (_, m) in sorted(out.items()))
    (DIST / "sitemap.xml").write_text('<?xml version="1.0" encoding="UTF-8"?>\n'
                                      f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>\n')
    (DIST / "robots.txt").write_text(f"User-agent: *\nAllow: /\nDisallow: /social/\n\nSitemap: {SITE}/sitemap.xml\n")
    # Queue of ready X posts that the posting assistant (Sunny) reads and publishes by hand; not linked from the site.
    posts = json.loads((ROOT / "data" / "x-posts.json").read_text())
    for x in posts:  # X counts any link as 23 characters; the post is text, a space, then the link
        assert len(x["text"]) + 1 + 23 <= 280 and x["url"].startswith(SITE), x["id"]
    assert len({x["id"] for x in posts}) == len(posts)
    (DIST / "social").mkdir(exist_ok=True)
    (DIST / "social" / "x.json").write_text(json.dumps(sorted(posts, key=lambda x: x["date"], reverse=True), indent=1, ensure_ascii=False))
    # llms.txt: plain index of every page for AI search tools (llmstxt.org format)
    meta = lambda doc, name: html.unescape(re.search(rf'<{name}>(.*?)</{name.split()[0]}>' if name == "title" else r'name="description" content="(.*?)"', doc).group(1))
    lines = "".join(f"- [{meta(doc, 'title')}]({SITE}{p}): {meta(doc, 'description')} Checked {m}.\n" for p, (doc, m) in sorted(out.items()))
    (DIST / "llms.txt").write_text("# AI Stack Prices\n\n> Independent pricing for AI tools, copied from each tool's official pricing page and dated. "
                                   "Prices stay in the currency of the official page. Some links are affiliate links; they never change the prices shown.\n\n"
                                   f"## Pages\n\n{lines}")
    # real 404 so unknown URLs are not served as the homepage
    (DIST / "404.html").write_text(page("Page not found", "This page does not exist. Every AI tool price on AI Stack Prices starts from the homepage.", "/404/",
                                        '<section class="mx-auto max-w-2xl py-24 text-center"><h1 class="text-4xl font-semibold text-white">Page not found</h1>'
                                        f'<p class="mt-6"><a class="{LINK}" href="/">Go to the homepage</a></p></section>').replace("<head>", '<head><meta name="robots" content="noindex">', 1))
    print(f"built {len(out)} page(s) into {DIST}: {', '.join(sorted(out))}")


if __name__ == "__main__":
    main()
