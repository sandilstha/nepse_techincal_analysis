"""Build the PDF: Q2 FY 2083/84 (Poush-end) earnings projection for 19 commercial banks.

    venv\\Scripts\\python.exe scripts\\q2_bank_projection_pdf.py [out.pdf]

Default output: Q2_FY2083-84_Bank_Projection.pdf on the Desktop. Reads MySQL only.

This is a snapshot for one quarter. It uses NRB months Shrawan-Kartik 2083 and projects
Mangsir and Poush. SPREAD (reported spreads) and READ (the comment on each bank) are typed
in by hand. When NRB publishes Mangsir, the script warns but still projects from Kartik:
the month lists in calc(), SPREAD and READ must be updated first.
"""
import os, sys, tempfile, django
from datetime import date
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nepse_project.settings")
django.setup()
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt
from fpdf import FPDF
from core_analysis.models import NrbInstitution
from core_analysis.services import nrb_monthly, nrb_kfi

_TMP = tempfile.TemporaryDirectory(prefix="q2pdf_")   # chart images, removed on exit
SP = _TMP.name
OUT = sys.argv[1] if len(sys.argv) > 1 else str(Path.home() / "Desktop" / "Q2_FY2083-84_Bank_Projection.pdf")
LAST_MONTH = "2083-07"   # newest NRB month used (Kartik)
SPREAD = {"ADBL": (3.45, "Kartik"), "CZBIL": (3.32, "Mangsir"), "EBL": (3.03, "Kartik"), "GBIME": (3.16, "Mangsir"),
 "HBL": (2.78, "Mangsir"), "KBL": (2.89, "Kartik"), "LSL": (3.06, "Kartik"), "MBL": (3.45, "Mangsir"),
 "NABIL": (3.21, "Kartik"), "NBL": (3.36, "Kartik"), "NICA": (3.19, "Kartik"), "NIMB": (2.91, "Mangsir"),
 "NMB": (3.35, "Mangsir"), "PCBL": (3.45, "Kartik"), "PRVU": (3.16, "Mangsir*"), "SANIMA": (3.29, "Mangsir"),
 "SBI": (3.21, "Kartik"), "SBL": (3.45, "Mangsir"), "SCB": (3.61, "Kartik")}
READ = {
 "NABIL": "Net interest income +16% YoY. LY Mangsir+Poush had a net provision write-back of about Rs 70 cr, which lifted LY profit; the projection assumes no such write-back, so growth over LY is earned without it.",
 "GBIME": "Interest income up modestly. Base already includes LY's heavy Rs 142 cr Mangsir+Poush provisioning; a lighter provision year would push profit toward the bull case.",
 "NIMB": "Profit to Kartik is already above LY's full Q2, mostly because last year was weak. NPL 8.9% and a large Ashwin provision keep the bear case live.",
 "KBL": "Net interest income ~24% lower YoY on a lower spread (2.89%). Profit to Kartik is still above LY (155 vs 118) because net provisions were Rs 45 cr against Rs 126 cr. High NPL (8.7%).",
 "PCBL": "One of the higher spreads (3.45%; only SCB is higher) with net interest income +11%. Interest suspense falling (-6%), a good quality sign. NPL 7.2% is the risk.",
 "EBL": "Lowest NPL of the 19 (0.5%); net interest income about flat (+1%). Watch the +86% jump in interest suspense since Shrawan - it can turn into provisions at Poush.",
 "SANIMA": "Spread widened (3.17 -> 3.29). Profit expected well above LY's weak Q2. Low NPL (2.9%).",
 "SBL": "Spread 3.45% (down from 3.68 at Q1), interest income +10%. LY Mangsir+Poush provisioning was tiny (Rs 4 cr) so base is near bull; a Q1-sized provision gives ~152 cr. Realistic 160-195.",
 "NMB": "Moderate growth. Base includes LY's Rs 84 cr quarter-end provisions; repeat of that keeps profit at ~185 cr.",
 "NBL": "Interest income down ~8%. Profit roughly flat vs LY in base; a repeat of Ashwin's Rs 70 cr provision would drop it below LY.",
 "SCB": "Highest spread (3.61%) but net interest income is flat and operating costs are higher. Profit to Kartik is below LY (85 vs 92), and LY Mangsir+Poush had a net provision write-back of about Rs 11 cr. Profit likely below LY.",
 "HBL": "Lowest spread (2.78%), interest income -11% YoY, NPL 8%, rising interest suspense (+16%). Profit likely below LY.",
 "MBL": "Flat interest income; profit near LY.",
 "PRVU": "Interest income -11% and highest NPL in the group (14.8%). Profit likely below LY. (Spread date assumed Mangsir.)",
 "SBI": "Spread improved (3.06 -> 3.21) but net interest income is ~3% lower YoY; profit below LY in base.",
 "CZBIL": "Weak profit to Kartik (Rs 34 cr) after a Rs 108 cr Ashwin provision. Base doubles LY only if quarter-end provisioning stays light - wide range.",
 "LSL": "Swing bank: LY booked Rs 253 cr provisions in Mangsir+Poush. Repeat -> ~20 cr; no repeat -> ~200 cr. Provisioning decides everything.",
 "ADBL": "Interest income -12%, almost no profit to Kartik after heavy Ashwin provisions. Bear case is a loss; Q2 weak in all cases.",
 "NICA": "Interest income -16%, NPL 9.8%. LY Q2 provisions Rs 125 cr; a repeat gives a small loss. Weakest outlook.",
}
TAX = 0.7
MN = {"04": "Shrawan", "05": "Bhadra", "06": "Ashwin", "07": "Kartik", "08": "Mangsir", "09": "Poush"}

def calc(sym, spr, mon):
    inst = NrbInstitution.objects.filter(symbol=sym).first()
    s = nrb_monthly.metrics(inst.nrb_code)
    if max(s) > LAST_MONTH:
        print(f"WARNING {sym}: NRB has data to {max(s)}, but this script still projects from {LAST_MONTH}")
    v = lambda p, k: (s.get(p) or {}).get(k)
    def mth(p, k):
        cur = v(p, k)
        if cur is None: return None
        if p.endswith("-04"): return cur
        y, m = p.split("-"); pv = v(f"{y}-{int(m)-1:02d}", k)
        return None if pv is None else cur - pv
    nii = lambda p: mth(p, "interest_income_ytd") - mth(p, "interest_expense_ytd")
    netprov = lambda p: (mth(p, "provision_ytd") or 0) - (mth(p, "writeback_ytd") or 0)
    months = ["2083-04", "2083-05", "2083-06", "2083-07"]
    lym = ["2082-04", "2082-05", "2082-06", "2082-07", "2082-08", "2082-09"]
    pre = [mth(p, "net_profit_ytd") + TAX * netprov(p) for p in months]
    niis = [nii(p) for p in months]
    kfi = {r["period"]: r for r in nrb_kfi.history(inst.nrb_code)}
    q1 = kfi.get("2083-06", {})
    q1s = q1.get("spread")
    ks = spr if mon == "Kartik" else ((q1s + spr) / 2 if q1s else spr)
    ratio = spr / ks
    nii_fut = [niis[3] * ratio * 1.005, niis[3] * ratio * 1.005 ** 2]
    avg_pre, avg_nii = sum(pre) / 4, sum(niis) / 4
    pre_fut = [avg_pre + TAX * (n - avg_nii) for n in nii_fut]
    ytd = v("2083-07", "net_profit_ytd")
    lyp = max(0.0, netprov("2082-08") + netprov("2082-09"))
    ash = max(0.0, netprov("2083-06"))
    K = v("2083-07", "interest_income_ytd") - v("2083-07", "interest_expense_ytd")
    paid = v("2083-07", "paid_up")
    d = dict(sym=sym, name=(inst.full_name or sym), spr=spr, mon=mon, q1s=q1s, npl=q1.get("npl"), car=q1.get("car"),
        base_rate=q1.get("base_rate"),
        nii_q2=(K + sum(nii_fut)) / 10, nii_ly=(v("2082-09", "interest_income_ytd") - v("2082-09", "interest_expense_ytd")) / 10,
        ytd=ytd / 10, bull=(ytd + sum(pre_fut)) / 10, base=(ytd + sum(pre_fut) - TAX * lyp) / 10,
        bear=(ytd + sum(pre_fut) - TAX * max(lyp, ash)) / 10, ly=v("2082-09", "net_profit_ytd") / 10,
        lyp=lyp / 10, ash=ash / 10, paid=paid / 10,
        dep=v("2083-07", "deposits") / 10, loans=v("2083-07", "loans") / 10,
        dep_ly=(v("2082-07", "deposits") or 0) / 10, loans_ly=(v("2082-07", "loans") or 0) / 10,
        susp=v("2083-07", "interest_suspense"), susp0=v("2083-04", "interest_suspense"),
        nii_m=[x / 10 for x in niis], nii_f=[x / 10 for x in nii_fut],
        nii_ly_m=[nii(p) / 10 for p in lym], prov_m=[netprov(p) / 10 for p in months],
        prov_ly_m=[netprov(p) / 10 for p in lym], np_m=[mth(p, "net_profit_ytd") / 10 for p in months],
        opex_ytd=(v("2083-07", "staff_expense_ytd") or 0) / 10 + (v("2083-07", "opex_ytd") or 0) / 10,
        comm_ytd=(v("2083-07", "commission_ytd") or 0) / 10, ii_ytd=v("2083-07", "interest_income_ytd") / 10,
        ie_ytd=v("2083-07", "interest_expense_ytd") / 10, prov_ytd=(v("2083-07", "provision_ytd") or 0) / 10)
    # ---- bonus / capital adjustment ----
    from datetime import date as _d
    from core_analysis.models import ProposedDividend
    ly_end, k_end, q2_end = _d(2026, 1, 14), _d(2026, 11, 16), _d(2027, 1, 14)
    paid_ly = v("2082-09", "paid_up") / 10
    divs = list(ProposedDividend.objects.filter(symbol=sym, bonus_percent__gt=0, bookclose_date__isnull=False))
    b_in = [x for x in divs if ly_end < x.bookclose_date <= k_end]          # already in Kartik paid-up
    b_post = [x for x in divs if k_end < x.bookclose_date <= q2_end]        # book-closed after Kartik
    pending = [x for x in ProposedDividend.objects.filter(symbol=sym, bonus_percent__gt=0, bookclose_date__isnull=True)]
    post_mult = 1.0
    for x in b_post: post_mult *= 1 + float(x.bonus_percent) / 100
    shares_q2 = d["paid"] * post_mult
    d.update(paid_ly=paid_ly, shares_q2=shares_q2)
    chg = (d["paid"] / paid_ly - 1) * 100
    bonus_in = 1.0
    for x in b_in: bonus_in *= 1 + float(x.bonus_percent) / 100
    other = (d["paid"] / paid_ly / bonus_in - 1) * 100
    parts = []
    for x in b_in: parts.append(f"{float(x.bonus_percent):g}% bonus (book close {x.bookclose_date})")
    if abs(other) >= 1: parts.append(f"~{other:.1f}% rights/other")
    note = ""
    if abs(chg) >= 0.5:
        note = f"Paid-up Rs {paid_ly:,.0f} cr at LY Q2 -> Rs {d['paid']:,.0f} cr at Kartik ({chg:+.1f}%): " + (" + ".join(parts) or "capital change") + "."
    for x in b_post:
        note += ("" if note else "Paid-up unchanged to Kartik;") + f" {float(x.bonus_percent):g}% bonus book-closed {x.bookclose_date} (after Kartik) added -> Q2-end paid-up Rs {shares_q2:,.0f} cr."
    for x in pending:
        note += f" Proposed {float(x.bonus_percent):g}% bonus (FY {x.fiscal_year}) not yet book-closed - not included."
    from core_analysis.models import PriceAdjustmentEvent
    for e in PriceAdjustmentEvent.objects.filter(symbol=sym, ex_date__gt=k_end, ex_date__lte=q2_end, reason__startswith="Rights"):
        note += (("" if note else "Paid-up unchanged to Kartik.") + f" NEPSE cut the previous close from {e.prior_close:,.0f} to {e.adjusted_prior_close:,.0f} on {e.ex_date} (share issue, type and size not confirmed) - new shares not included; "
                 f"if allotted before Poush-end, profit or loss per share would be smaller.")
    d["cap_note"] = note.strip()
    d["eps"] = lambda x: x * 200 / d["shares_q2"]                 # Q2 x 2 / shares at Q2-end
    d["eps_ly_rep"] = d["ly"] * 200 / paid_ly                      # as reported last year
    d["eps_ly_adj"] = d["ly"] * 200 / d["shares_q2"]               # bonus-adjusted to today's shares
    d["susp_chg"] = (d["susp"] / d["susp0"] - 1) * 100 if d["susp"] and d["susp0"] else None
    return d

banks = sorted([calc(s, *v) for s, v in SPREAD.items()], key=lambda d: -d["base"])

# ---------- charts ----------
C_BEAR, C_BASE, C_BULL, C_LY = "#d9534f", "#2b6cb0", "#38a169", "#718096"
fig, ax = plt.subplots(figsize=(11, 5.2), dpi=160)
x = range(len(banks))
for i, d in enumerate(banks):
    ax.plot([i, i], [d["bear"], d["bull"]], color="#cbd5e0", lw=6, solid_capstyle="round", zorder=1)
ax.scatter(x, [d["base"] for d in banks], color=C_BASE, s=46, zorder=3, label="Base projection")
ax.scatter(x, [d["ly"] for d in banks], color=C_LY, marker="_", s=260, lw=2.4, zorder=2, label="LY Q2 actual")
ax.plot([], [], color="#cbd5e0", lw=6, label="Bear - bull range")
ax.set_xticks(list(x)); ax.set_xticklabels([d["sym"] for d in banks], fontsize=9)
ax.set_ylabel("Net profit, Rs crore"); ax.axhline(0, color="#a0aec0", lw=0.8)
ax.grid(axis="y", color="#edf2f7"); ax.spines[["top", "right"]].set_visible(False)
ax.legend(frameon=False, fontsize=9, loc="upper right")
ax.set_title("Q2 FY 2083/84 net profit projection vs last year", fontsize=12, loc="left")
fig.tight_layout(); fig.savefig(SP + r"\c_np.png"); plt.close(fig)

fig, ax = plt.subplots(figsize=(11, 4.4), dpi=160)
g = [(d["nii_q2"] / d["nii_ly"] - 1) * 100 for d in banks]
order = sorted(range(len(banks)), key=lambda i: -g[i])
ax.bar([banks[i]["sym"] for i in order], [g[i] for i in order],
       color=[C_BULL if g[i] >= 0 else C_BEAR for i in order], width=0.65)
for k, i in enumerate(order):
    ax.text(k, g[i] + (0.6 if g[i] >= 0 else -0.6), f"{g[i]:+.0f}%", ha="center", va="bottom" if g[i] >= 0 else "top", fontsize=8)
ax.axhline(0, color="#a0aec0", lw=0.8); ax.set_ylabel("YoY change, %")
ax.spines[["top", "right"]].set_visible(False); ax.grid(axis="y", color="#edf2f7")
ax.set_title("Q2 net interest income (projected) vs LY Q2", fontsize=12, loc="left"); ax.tick_params(axis="x", labelsize=9)
fig.tight_layout(); fig.savefig(SP + r"\c_nii.png"); plt.close(fig)

for d in banks:
    fig, axs = plt.subplots(1, 2, figsize=(10, 3.2), dpi=150)
    labs = ["Shr", "Bha", "Ash", "Kar", "Man", "Pou"]
    ax = axs[0]
    ax.bar([i - 0.2 for i in range(6)], d["nii_ly_m"], width=0.4, color="#cbd5e0", label="FY 82/83")
    ax.bar([i + 0.2 for i in range(4)], d["nii_m"], width=0.4, color=C_BASE, label="FY 83/84 actual")
    ax.bar([i + 0.2 for i in (4, 5)], d["nii_f"], width=0.4, color=C_BASE, alpha=0.4, hatch="//", label="Projected")
    ax.set_xticks(range(6)); ax.set_xticklabels(labs); ax.set_title("Monthly net interest income (Rs cr)", fontsize=9, loc="left")
    ax.legend(fontsize=7, frameon=True, loc="lower left", framealpha=0.9); ax.spines[["top", "right"]].set_visible(False); ax.tick_params(labelsize=8)
    ax = axs[1]
    ax.bar([i - 0.2 for i in range(6)], d["prov_ly_m"], width=0.4, color="#cbd5e0", label="FY 82/83")
    ax.bar([i + 0.2 for i in range(4)], d["prov_m"], width=0.4, color=C_BEAR, label="FY 83/84")
    ax.axhline(0, color="#a0aec0", lw=0.8)
    ax.set_xticks(range(6)); ax.set_xticklabels(labs); ax.set_title("Monthly net provisions (Rs cr)", fontsize=9, loc="left")
    ax.legend(fontsize=7, frameon=False); ax.spines[["top", "right"]].set_visible(False); ax.tick_params(labelsize=8)
    fig.tight_layout(); fig.savefig(SP + rf"\c_{d['sym']}.png"); plt.close(fig)

# ---------- PDF ----------
def f(x, nd=1):
    return "-" if x is None else f"{x:,.{nd}f}"

class P(FPDF):
    def header(self):
        if self.page_no() == 1: return
        self.set_font("A", "", 8); self.set_text_color(120)
        self.cell(0, 6, "Q2 FY 2083/84 projection - commercial banks", align="L")
        self.cell(0, 6, f"Page {self.page_no()}", align="R", new_x="LMARGIN", new_y="NEXT"); self.ln(2)
        self.set_text_color(0)
    def footer(self):
        self.set_y(-12); self.set_font("A", "", 7); self.set_text_color(140)
        self.cell(0, 5, "Projection from NRB monthly statistics (to Kartik 2083) + reported spreads. Not an official figure; not investment advice.", align="C")
        self.set_text_color(0)
    def h1(self, t):
        self.set_font("A", "B", 15); self.set_text_color(26, 54, 93); self.cell(0, 9, t, new_x="LMARGIN", new_y="NEXT"); self.set_text_color(0); self.ln(1)
    def h2(self, t):
        self.set_font("A", "B", 11); self.set_text_color(43, 108, 176); self.cell(0, 7, t, new_x="LMARGIN", new_y="NEXT"); self.set_text_color(0)
    def para(self, t, size=9.5):
        self.set_font("A", "", size); self.multi_cell(0, 5, t, new_x="LMARGIN", new_y="NEXT"); self.ln(1)
    def bullets(self, items, size=9.5):
        self.set_font("A", "", size)
        for it in items:
            self.set_x(self.l_margin + 3); self.multi_cell(0, 5, "\u2022  " + it, new_x="LMARGIN", new_y="NEXT")
        self.ln(1)
    def table(self, head, rows, widths, aligns=None, size=8, hl=None):
        self.set_font("A", "B", size); self.set_fill_color(26, 54, 93); self.set_text_color(255)
        for h, w in zip(head, widths): self.cell(w, 6.5, h, border=0, align="C", fill=True)
        self.ln(); self.set_text_color(0); self.set_font("A", "", size)
        for r_i, r in enumerate(rows):
            fill = r_i % 2 == 0
            self.set_fill_color(242, 246, 250)
            for c_i, (c, w) in enumerate(zip(r, widths)):
                bold = hl and c_i in hl
                self.set_font("A", "B" if bold else "", size)
                self.cell(w, 5.8, str(c), border=0, align=(aligns[c_i] if aligns else "C"), fill=fill)
            self.ln()
        self.ln(2)

pdf = P(orientation="L", format="A4"); pdf.set_auto_page_break(True, 14); pdf.set_margins(12, 10, 12)
pdf.add_font("A", "", r"C:\Windows\Fonts\arial.ttf"); pdf.add_font("A", "B", r"C:\Windows\Fonts\arialbd.ttf")

# Cover / summary
pdf.add_page()
pdf.set_font("A", "B", 22); pdf.set_text_color(26, 54, 93)
pdf.cell(0, 12, "Q2 FY 2083/84 Earnings Projection", new_x="LMARGIN", new_y="NEXT")
pdf.set_font("A", "", 12); pdf.set_text_color(90)
pdf.cell(0, 7, f"19 commercial banks  |  Poush-end (second quarter)  |  Prepared {date.today()}", new_x="LMARGIN", new_y="NEXT")
pdf.set_text_color(0); pdf.ln(4)
pdf.h2("Key takeaways")
up = [d["sym"] for d in banks if d["base"] > d["ly"] * 1.1]
dn = [d["sym"] for d in banks if d["base"] < d["ly"] * 0.95]
pdf.bullets([
 f"Expected to beat last year's Q2 by >10% (base case): {', '.join(up)}.",
 f"Expected below last year's Q2 (base case): {', '.join(dn)}.",
 "NABIL is the standout: net interest income +16% YoY and the highest projected profit.",
 "Swing banks where provisions decide the result: LSL (Rs 20-198 cr), NICA (loss to Rs 75 cr), CZBIL (Rs 12-88 cr), ADBL (loss to Rs 31 cr).",
 "Net interest income is shrinking YoY at KBL, NICA, ADBL, HBL, PRVU and NBL; growing fastest at NABIL, PCBL, SBL.",
 "Interest suspense (accrued but unpaid interest) jumped at EBL (+86% since Shrawan), HBL (+16%), SBL (+14%), LSL (+13%) - an early-warning sign for Poush provisions.",
])
pdf.image(SP + r"\c_np.png", x=12, w=200)

# Summary table
pdf.add_page(); pdf.h1("Summary table (Rs crore)")
head = ["Bank", "Spread", "Month", "Q1 spr", "Q2 NII", "LY NII", "NII YoY", "NP Kartik", "Bear", "Base", "Bull", "LY Q2 NP", "vs LY",
        "EPS base", "LY EPS adj", "LY EPS rep", "NPL Q1"]
w = [15, 14, 17, 13, 16, 16, 14, 17, 15, 15, 15, 17, 14, 16, 18, 18, 13]
rows = []
for d in banks:
    rows.append([d["sym"], f"{d['spr']:.2f}%", d["mon"], f(d["q1s"], 2), f(d["nii_q2"]), f(d["nii_ly"]),
                 f"{(d['nii_q2']/d['nii_ly']-1)*100:+.0f}%", f(d["ytd"]), f(d["bear"]), f(d["base"]), f(d["bull"]), f(d["ly"]),
                 f"{(d['base']/d['ly']-1)*100:+.0f}%" if d["ly"] > 0 else "n/m", f(d["eps"](d["base"])),
                 f(d["eps_ly_adj"]), f(d["eps_ly_rep"]), f(d["npl"], 2)])
pdf.table(head, rows, w, hl={9, 13}, size=7.5)
pdf.para("NII = net interest income, six months Shrawan-Poush. NP = net profit. EPS = annualized: Q2 net profit x 2 / number of shares (Rs 100 par). "
         "EPS base uses shares at Q2-end (Kartik paid-up + any bonus book-closed after Kartik). LY EPS adj = LY Q2 profit on today's shares "
         "(bonus-adjusted, like-for-like). LY EPS rep = LY Q2 profit on LY paid-up (as reported last year). "
         "* PRVU's spread month assumed Mangsir. n/m = not meaningful (LY loss).", 7.5)
pdf.h2("Note: bonus / capital adjustment")
pdf.bullets([f"{d['sym']}: {d['cap_note']}" for d in sorted(banks, key=lambda d: d["sym"]) if d["cap_note"]]
            + ["No change in paid-up since LY Q2: " + ", ".join(sorted(d["sym"] for d in banks if not d["cap_note"])) + "."], 7.8)
pdf.ln(3)
if pdf.get_y() > 90: pdf.add_page()
pdf.h1("Net interest income growth")
pdf.image(SP + r"\c_nii.png", x=12, w=245)

# Method
pdf.add_page(); pdf.h1("Method")
pdf.h2("Data")
pdf.bullets([
 "NRB monthly bank statistics (balance sheet + income statement, YTD) - available through Kartik 2083 (month 4). Mangsir and Poush are projected.",
 "NRB quarterly key financial indicators (Ashwin 2083 / Q1): spread, NPL, CAR, base rate.",
 "Reported interest spread (from the table you supplied) - the latest monthly spread each bank published (Kartik or Mangsir).",
 "Validation: NRB monthly figures matched the published quarterly reports exactly for SBL (LY Q1 NP 32.41, Q1 FY83/84 NP 85.16, LY Q2 NP 132.67, NII 432.8).",
])
pdf.h2("Projection steps (per bank)")
pdf.bullets([
 "1. Pre-provision profit after tax for each month Shrawan-Kartik = net profit + 70% x (provisions - write-backs). Average of the four months = run-rate.",
 "2. Future NII per month = Kartik NII x (reported spread / Kartik spread) x 1.005 per month loan growth. If the bank reported a Mangsir spread, Kartik spread is estimated as the average of Q1 spread and the Mangsir figure.",
 "3. Future pre-provision profit = run-rate + 70% x (future NII - average NII). Tax assumed 30%.",
 "4. Q2 net profit = profit booked to Kartik + Mangsir & Poush pre-provision profit - 70% x scenario provision.",
])
pdf.h2("Provision scenarios")
pdf.table(["Scenario", "Mangsir + Poush net provision assumed"], [
 ["Bull", "None (zero net provision)"],
 ["Base", "Same as last year's Mangsir + Poush net provision"],
 ["Bear", "Larger of last year's Mangsir + Poush, or the Ashwin 2083 (Q1-end) provision"]], [40, 200], aligns=["L", "L"], size=9)
pdf.h2("Accuracy and caveats")
pdf.bullets([
 "Backtest on SBL over 7 quarters: error < 10% when quarter-end provisions were small; 20-140% when they were large. Provisions are the dominant uncertainty, which is why three scenarios are shown.",
 "The Q1 NII check (actual NII vs avg loans x spread) was within ~1% once Ashadh (year-end) was excluded.",
 "Spread is a weighted-average NRB definition; it does not capture fee income, trading gains, or one-off items.",
 "Base equals bull for banks with no LY Mangsir+Poush net provision (NABIL, SCB had net write-backs, counted as zero). Base equals bear where LY provisions exceeded Ashwin's (GBIME, NMB, LSL, NICA, SBI).",
 "Interest suspense data is missing for GBIME, KBL, SANIMA, NICA and SCB.",
 "Figures will be refreshed when NRB publishes Mangsir 2083 statistics (one less month to project).",
])

# Per bank pages
for d in banks:
    pdf.add_page()
    pdf.h1(f"{d['sym']}  -  {d['name']}")
    pdf.set_font("A", "B", 10)
    tone = (56, 161, 105) if d["base"] > d["ly"] * 1.05 else ((217, 83, 79) if d["base"] < d["ly"] * 0.95 else (160, 120, 20))
    pdf.set_text_color(*tone)
    pdf.cell(0, 6, f"Base Q2 net profit Rs {d['base']:.1f} cr  (range {d['bear']:.1f} - {d['bull']:.1f})   vs LY Rs {d['ly']:.1f} cr", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0); pdf.para(READ[d["sym"]])
    y0 = pdf.get_y()
    # left: inputs
    pdf.set_font("A", "B", 9)
    def kv(x, items, wk=52, wv=32):
        pdf.set_y(y0)
        for k, val in items:
            pdf.set_x(x); pdf.set_font("A", "", 8.5); pdf.cell(wk, 5.3, k)
            pdf.set_font("A", "B", 8.5); pdf.cell(wv, 5.3, val, align="R", new_x="LMARGIN", new_y="NEXT")
    sc = f"{d['susp_chg']:+.0f}%" if d["susp_chg"] is not None else "n/a"
    kv(12, [("Reported spread", f"{d['spr']:.2f}% ({d['mon']})"), ("Q1 (Ashwin) spread", f(d["q1s"], 2) + "%"),
            ("Base rate Q1", f(d["base_rate"], 2) + "%"), ("NPL Q1", f(d["npl"], 2) + "%"), ("CAR Q1", f(d["car"], 2) + "%"),
            ("Paid-up capital", f"Rs {f(d['paid'])} cr"), ("Deposits (Kartik)", f"Rs {f(d['dep'], 0)} cr"),
            ("Loans (Kartik)", f"Rs {f(d['loans'], 0)} cr"),
            ("Loan growth YoY", f"{(d['loans']/d['loans_ly']-1)*100:+.1f}%" if d["loans_ly"] else "-"),
            ("Interest suspense chg", sc)])
    kv(112, [("Interest income to Kartik", f(d["ii_ytd"])), ("Interest expense to Kartik", f(d["ie_ytd"])),
             ("NII to Kartik", f(d["ii_ytd"] - d["ie_ytd"])), ("Commission income", f(d["comm_ytd"])),
             ("Staff + other opex", f(d["opex_ytd"])), ("Provisions to Kartik", f(d["prov_ytd"])),
             ("Net profit to Kartik", f(d["ytd"])), ("Ashwin provision", f(d["ash"])),
             ("LY Mangsir+Poush provision", f(d["lyp"])), ("Projected NII Man / Pou", f"{d['nii_f'][0]:.1f} / {d['nii_f'][1]:.1f}")], wk=56)
    pdf.set_y(y0); pdf.set_x(205)
    pdf.set_font("A", "B", 8.5); pdf.set_fill_color(26, 54, 93); pdf.set_text_color(255)
    for h, ww in (("Q2", 22), ("Net profit", 24), ("EPS ann.", 20)): pdf.cell(ww, 6, h, align="C", fill=True)
    pdf.ln(); pdf.set_text_color(0)
    for lab, val, e in (("Bear", d["bear"], d["eps"](d["bear"])), ("Base", d["base"], d["eps"](d["base"])),
                        ("Bull", d["bull"], d["eps"](d["bull"])), ("LY adj.", d["ly"], d["eps_ly_adj"]),
                        ("LY reported", d["ly"], d["eps_ly_rep"])):
        pdf.set_x(205); pdf.set_font("A", "B" if lab == "Base" else "", 8.5)
        pdf.cell(22, 5.4, lab, align="L"); pdf.cell(24, 5.4, f(val), align="R"); pdf.cell(20, 5.4, f(e), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(205); pdf.set_font("A", "", 8.5)
    pdf.cell(22, 5.4, "Q2 NII", align="L"); pdf.cell(24, 5.4, f(d["nii_q2"]), align="R"); pdf.cell(20, 5.4, f"LY {f(d['nii_ly'])}", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(205); pdf.set_font("A", "", 7)
    pdf.cell(66, 4.5, f"Shares at Q2-end: {d['shares_q2']/100:,.2f} cr (paid-up Rs {d['shares_q2']:,.0f} cr)", new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(y0 + 54)
    pdf.set_font("A", "B", 8); pdf.set_text_color(120, 80, 0)
    pdf.multi_cell(0, 4.3, "Bonus / capital note: " + (d["cap_note"] or "No change in paid-up capital since LY Q2; reported and adjusted EPS are the same."),
                   new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0)
    pdf.set_y(max(pdf.get_y() + 1, y0 + 60))
    pdf.image(SP + rf"\c_{d['sym']}.png", x=12, w=255)

pdf.output(OUT); print("saved", OUT, pdf.page_no(), "pages")
