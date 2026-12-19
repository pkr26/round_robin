"""A labelled corpus of quote/passage pairs for deliberation/quotes.py verify() (rd-3 acceptance 1). Not a test module:
test_quotes.py imports it.

Each entry is (passage, quote, claim, calculations, expected): ``passage`` and each of ``calculations`` name a text of
PASSAGES, and ``expected`` is the result the rules of the module's docstring give, set by hand from those rules. Labels set
from a reader's own rules cannot show that the rules are wrong, so test_quotes.py also checks false accepts without them,
with three independent-oracle properties that write numbers whose values or written forms they know. The first writes
amounts in digits and checks that a verified claim states one of the values or writes a passage's numeral as the passage
writes it; the second writes amounts in English words, or in digits with a scale word, a suffix or a scale character, and
checks that a verified claim states one of the values; the third writes numbers in each form of its own list (counts,
ordinals, fractions, multiples, groups, quantifiers, "a" or "an" with a unit of time, Roman numerals, percentages, and
letters or a scale abbreviation after digits) and checks that a verified claim writes a number as the passage writes one.
The pairs of the lead's catch-all (rd-3 notes, 2026-12-19 04:25) label a claim missing when it holds a quantity-shaped word
that neither its quote nor a calculation it cites holds as the claim writes it. The known limits ADR 0025 names, claims that
verify although their quote contradicts them, are pinned in test_quotes.py's
test_each_known_limit_adr_0025_names_behaves_as_it_says and are not pairs here. Invisible characters, combining marks and
lookalikes are written as escapes, so that each entry can be read for what it holds.
"""

from __future__ import annotations

import unicodedata

V, M, S, N = "verified", "mismatch", "too_short", "numbers_missing"

PASSAGES = {
    # Curly apostrophe and quotes, a no-break space after "month." and en dashes.
    "supplier": ("Supplier B\u2019s \u201cTagMaster\u201d subscription costs USD 1,600.00 upfront and USD 20.00 per month.\u00a0Installation is "
                 "quoted separately \u2013 usually within 6\u20138 weeks of order."),
    # The fi and fl ligatures, line breaks and a blank line written with CR LF.
    "ligatures": "The \ufb01nal invoice includes:\n- of\ufb01ce setup and on-site training (2 days)\r\n\r\nPayment is due within 30 days of delivery; late fees are \ufb02at.",
    # Full-width digits, comma and parentheses.
    "fullwidth": "保証期間は\uff11\uff12か月です。月額料金は\uff12\uff0c\uff15\uff10\uff10円\uff08税込\uff09です。",
    "rupee": "Annual maintenance: \u20b9 45,000 (incl. GST) \u2014 payable in advance; on-site visits within 48 hours.",
    "naira": "Delivery to Lagos costs \u20a6150,000 and takes 14 working days from payment.",
    # Polish letters, and a no-break space between "1" and "200".
    "polish": "Dostawa do \u0141odzi w ci\u0105gu 5 dni; \u017ar\u00f3d\u0142o zasilania i monta\u017c s\u0105 w cenie 1\u00a0200 z\u0142.",
    # Romanian s and t with comma below (U+0219, U+021B) and i with circumflex.
    "romanian": "Instalarea se face \u00een Bucure\u0219ti, iar garan\u021bia este de 24 de luni de la livrare.",
    "german": "Die Lieferung erfolgt innerhalb von 10 Werktagen; der Preis betr\u00e4gt 1.600,00 \u20ac netto zzgl. 19 % MwSt.",
    # Accents written as combining marks after their letters.
    "decomposed": "Cafe\u0301 Rene\u0301 serves cre\u0300me bru\u0302le\u0301e for 12.50 EUR per portion.",
    "owner": "Our lease ends in March and the landlord wants a 20% increase from April 1.",
    # Two quote lines as the evidence pack renders them.
    "quote_lines": ("O2 TagMaster subscription - upfront cost - upfront 1,600.00 USD - once\n"
                    "O2 TagMaster subscription - Monthly recurring cost - recurring 20.00 USD - monthly"),
    "hangul": "\uc124\uce58\ub294 \uc8fc\ubb38 \ud6c4 14\uc77c \uc774\ub0b4\uc5d0 \uc644\ub8cc\ub429\ub2c8\ub2e4. \ube44\uc6a9\uc740 120,000\uc6d0\uc785\ub2c8\ub2e4.",
    # Zero-width spaces, a soft hyphen and directional isolates, all format characters.
    "invisible": ("Support hours: 9\u200b\u2013\u200b17 (Mon\u2013Fri) \U0001F44D. The fee is instal\u00adlation-inclusive; call \u2066+1 555 0100\u2069."),
    "calc": "O1 LabelPro 300 printer: 12-month cost 1,600.00 USD. Within the budget of 2,500.00 USD.",
    "calc_o2": "O2 TagMaster subscription: 12-month cost 1,840.00 USD. Within the budget of 2,500.00 USD.",
    "vat_calc": "VAT at 19 % on 1,600.00 EUR is 304.00 EUR.",
    # Numbers in several forms; the last two are 300 in Arabic-Indic and in full-width digits.
    "numbers": "Prices: 1,600 / 1.600.000 / 2,5 / 12,99 / 0,600 / 1.600 / 15.12.2026 / 1,2,3 / \u0663\u0660\u0660 / \uff13\uff10\uff10.",
    "empty": "",
    "half": "The setup fee is USD 1,600.50, payable in 3 installments of USD 533.50.",
    # The passages of round 1's review: amounts written against a currency code, and one written after it and a space.
    "glued": "The upfront fee is USD1,600 and the monthly fee is USD20.",
    "install": "The installation costs USD 700 and is paid on delivery.",
    # German "." groups thousands; German "," marks the decimals.
    "german_price": "Der Preis betr\u00e4gt 2.500 \u20ac netto, zahlbar bei Lieferung.",
    "error_rate": "Die Fehlerquote liegt bei 1,500 % im Jahr.",
    # A narrow no-break space (U+202F) groups French thousands; Swiss writes an apostrophe or a right single quotation mark.
    "french": "Au total, le prix est de 1\u202f600,00 \u20ac HT.",
    "swiss": "Der Preis ist CHF 1'600.00 netto, oder CHF 1\u2019700.00 brutto.",
    # Indian grouping; Arabic-Indic digits with the Arabic thousands separator (U+066C), and with a comma.
    "indian": "Annual maintenance costs \u20b91,00,000 and the system costs \u20b912,50,000 in all.",
    "arabic": "In total the price is \u0661\u066c\u0666\u0660\u0660 dirhams.",
    "arabic_comma": "The annual fee is \u0661,\u0666\u0660\u0660 dirhams, paid in advance.",
    # A decimal point with no digit before it, a version, an exponent, fractions and a kwacha amount.
    "marks": "Each label costs USD .50 extra; the firmware is v2.1.3 and handles 1.5e3 labels.",
    "fractions": "Delivery takes 1/2 day, or \u00bd day for express orders.",
    "kwacha": "The setup fee is K1,500 in all.",
    # Dates, a range and a 40-digit amount.
    "dates": "The offer is valid until 15.12.2026; delivery is due on 2026-12-15.",
    # A date written with CJK unit characters between its digits, and a warranty in months.
    "cjk_date": "\u7d0d\u671f\u306f2026\u5e7412\u670815\u65e5\u3067\u3059\u3002\u4fdd\u8a3c\u306f12\u304b\u6708\u3067\u3059\u3002",
    "range": "Delivery takes 6\u20138 weeks from the order.",
    # A sign, and a "." directly before an amount.
    "discount": "A discount of -20% applies to the first order.",
    "rs_dot": "Annual maintenance costs Rs.1,600 in all.",
    "long": "The reference total is 1234567890123456789012345678901234567890 units.",
    # Hindi: vowel signs (categories Mc and Mn), viramas and anusvaras (Mn), all combining marks that NFKC leaves as they are.
    "hindi": ("\u0938\u094d\u0925\u093e\u092a\u0928\u093e \u0936\u0941\u0932\u094d\u0915 4,500 \u0930\u0941\u092a\u092f\u0947 \u0939\u0948 "
              "\u0914\u0930 \u0921\u093f\u0932\u0940\u0935\u0930\u0940 7 \u0926\u093f\u0928\u094b\u0902 \u092e\u0947\u0902 "
              "\u0939\u094b\u0917\u0940\u0964"),
    # Yoruba: a tone mark on a vowel with a dot below, which has no precomposed form, so it stays a separate mark.
    "yoruba": ("\u1eb8r\u00f9 n\u00e1\u00e0 m\u00e1a d\u00e9 n\u00ed \u1ecdj\u1ecd\u0301 m\u00e9je, ow\u00f3 r\u1eb9\u0300 s\u00ec "
               "j\u1eb9\u0301 \u20a625,000."),
    # Numbers written in words.
    "words": ("Installation is finished within two weeks of the order, the warranty runs for twenty-four months, and support visits "
              "happen twice a year."),
    # Two of Tier 0's supplier facts (backend/tests/tier0/briefs.py).
    "retention": "Deletes records after two years.",
    "locations": "Supports only one shop location.",
    # A scale word, a "k" suffix and a phrase of number words.
    "scale": ("The framework contract is worth USD 2 million over three years, with a USD 15k setup fee and a minimum of two hundred "
              "and fifty units."),
    "point": "The deal is worth one point five million dollars in all.",
    # A Japanese price with the scale characters for 10,000 and 1,000 after its digits, and a Korean one with the scale
    # character for 10,000.
    "cjk_scale": "\u6708\u984d\u306f1.5\u4e07\u5186\u3001\u521d\u671f\u8cbb\u7528\u306f3\u5343\u5186\u3067\u3059\u3002",
    "hangul_scale": "\uc6d4 \uc774\uc6a9\ub8cc\ub294 15\ub9cc\uc6d0\uc785\ub2c8\ub2e4.",
    "lakh": "The annual contract costs \u20b91.5 lakh in all.",
    # Halves, and an amount in words with a comma between its groups.
    "halves": ("Training takes one and a half days, delivery takes 2 and a half weeks, and the deal is worth half a million "
               "dollars."),
    "spelled": "The contract is worth one million, two hundred thousand dollars over its term.",
    # Round 4's review: one passage for each of its six reproductions.
    "lead": "Cobalt delivers within 14 days of the order.",
    "warranty6": "The warranty runs for 6 months from delivery.",
    "tier": "The second-year licence fee is USD 1,200 and support is included.",
    "booking": "Installation is booked for the twenty-third of March.",
    "shops": "Amber supports three shop locations on the standard plan.",
    "half_fee": "Half of the fee is due on signing and the rest on delivery.",
    # Each kind of number word, and "a" or "an" with a unit of time.
    "articles": "Cobalt delivers within a working day, the warranty runs for a year, and a technician visits once a month.",
    "ordinals": "The first-year fee is USD 900, the twenty-first licence is free, and the 2nd site pays half.",
    "fraction_words": "Two thirds of the fee is due on signing and a quarter on delivery.",
    "multiples": "Amber supports a single shop location, its fee doubled after a year, and usage grew tenfold.",
    "groups": "The kit holds a pair of printers and a dozen rolls of labels.",
    "scale_space": "The contract is worth USD 2 M and the setup fee is USD 15 k.",
    # The forms of the reader's fail-closed rules: vague words, Roman numerals, percentages, letters after digits and other
    # scale abbreviations, and CJK numerals.
    "vague": "Cobalt delivers within a few days of the order, and Amber supports several shop locations.",
    "printers": "The kit holds three printers on the standard plan.",
    "tier3": "Support is offered at Tier III on the standard plan.",
    "discount_usd": "A discount of USD 20 applies to the first order.",
    "percent": "A discount of 20% applies to the first order, and VAT is 19 percent.",
    "abbreviations": "The contract is worth USD 2MM, the fit-out USD 2 mln and the deposit 2 grand.",
    "kanji": "\u4fdd\u8a3c\u671f\u9593\u306f\u5341\u4e8c\u304b\u6708\u3067\u3059\u3002",
    # The catch-all's quantity-shaped words (the lead's acceptance of 2026-12-19 04:25), written in the passage as a claim
    # writes them, a calculation that holds one, a handle used as a currency, and round 5's review's passages.
    "shaped": ("The trial lasts fourty days, usage grew manyfold, each label is octuple-checked, twentyfive sites are covered, "
               "the 12-month warranty is included and the kit is model TY0."),
    "trial_calc": "C2 Cobalt trial: fourty days at no cost.",
    "folded": "The plan gives fourtyfold units in all.",
    "kwacha_unit": "Costs are K10 per unit.",
    "monthly_licence": "The licence costs USD 20 a month in all.",
    "users": "Amber supports 3 users on the standard plan.",
    "users_zillions": "Amber supports zillions of users on the enterprise plan.",
    "worth": "The contract is worth PLN 2 per seat each month.",
    # Scale abbreviations of round 5's review after digits, in a passage: each numeral has no value.
    "abbreviated": "The contract is worth PLN 2 Millionen, the fit-out EUR 15 Tsd. and the deposit PLN 3 mld.",
    # A Roman numeral character, which NFKC writes as the letters "III".
    "tier_roman": "Support is offered at Tier \u2162 on the standard plan.",
}

NUMBERS = PASSAGES["numbers"]

CORPUS = (
    # --- supplier: quotation marks, spaces, dashes, wrapping, lengths, changes, numbers ---
    ("supplier", "Supplier B\u2019s \u201cTagMaster\u201d subscription", "", (), V),
    ("supplier", "Supplier B's \"TagMaster\" subscription", "", (), V),
    ("supplier", "Supplier B's 'TagMaster' subscription", "", (), V),
    ("supplier", "Supplier B\u2019s \u00abTagMaster\u00bb subscription", "", (), V),
    ("supplier", "Supplier B\u2018s \u201eTagMaster\u201c subscription", "", (), V),
    ("supplier", "costs USD 1,600.00 upfront", "", (), V),
    ("supplier", "costs USD\u00a01,600.00\u00a0upfront", "", (), V),
    ("supplier", "costs  USD   1,600.00\tupfront", "", (), V),
    ("supplier", "per month. Installation is quoted", "", (), V),
    ("supplier", "per month.\nInstallation is quoted", "", (), V),
    ("supplier", "quoted separately - usually within 6-8 weeks", "", (), V),
    ("supplier", "quoted separately \u2014 usually within 6\u20148 weeks", "", (), V),
    ("supplier", "quoted separately \u2212 usually within 6\u22128 weeks", "", (), V),
    ("supplier", "\"costs USD 1,600.00 upfront\"", "", (), V),
    ("supplier", "\u201ccosts USD 1,600.00 upfront\u201d", "", (), V),
    ("supplier", "  costs USD 1,600.00 upfront  ", "", (), V),
    ("supplier", "USD 20.00", "", (), S),
    ("supplier", "per month", "", (), S),
    ("supplier", "6\u20138 weeks", "", (), S),
    ("supplier", "\"\"\"USD 1,600\"\"\"", "", (), S),
    ("supplier", "costs USD 1,700.00 upfront", "", (), M),
    ("supplier", "costs USD 1,600.00 up front", "", (), M),
    ("supplier", "costs usd 1,600.00 upfront", "", (), M),
    ("supplier", "Installation is included in the price", "", (), M),
    ("supplier", "Installation is quoted separately \u2013 usually within 4\u20136 weeks", "", (), M),
    ("supplier", "costs USD 1,600.00 ... per month", "", (), M),
    # "a month" is a numeral its quote does not hold: "a" or "an" with a unit of time is read in every sense, so "per month"
    # does not support "a month" (a documented false reject; the restated claim, with "per month", is among the pairs of round 4's
    # review below).
    ("supplier", "costs USD 1,600.00 upfront and USD 20.00 per month", "B costs USD 1,600 upfront and USD 20 a month", (), N),
    ("supplier", "costs USD 1,600.00 upfront", "B costs $1600 upfront", (), V),
    ("supplier", "costs USD 1,600.00 upfront", "B costs 1,600 upfront, plus 900 for installation", (), N),
    ("supplier", "Installation is quoted separately", "installation costs USD 900", (), N),
    ("supplier", "Installation is quoted separately", "installation is quoted separately", (), V),
    # "6-8" is one numeral, with no value: it supports only a numeral written the same.
    ("supplier", "usually within 6\u20138 weeks of order", "it takes 6 to 8 weeks", (), N),
    ("supplier", "usually within 6\u20138 weeks of order", "it takes 6\u20138 weeks", (), V),
    ("supplier", "usually within 6\u20138 weeks of order", "it takes up to 10 weeks", (), N),
    # The handles O2 and E2 are quantity-shaped words this quote does not hold; the claim without them verifies.
    ("supplier", "costs USD 1,600.00 upfront", "O2 (E2) costs 1,600", (), N),
    ("supplier", "costs USD 1,600.00 upfront", "B costs 1,600", (), V),
    ("supplier", "costs USD 1,600.00 upfront", "costs 1.600", (), N),
    ("supplier", "costs USD 1,600.00 upfront", "costs 1,600.00", (), V),
    ("supplier", "costs USD 1,600.00 upfront", "costs 1600.0", (), V),
    ("supplier", "costs USD 1,600.00 upfront", "costs 16,00", (), N),
    ("supplier", "Supplier B\u2019s \u201cTagMaster\u201d subscription costs", "Supplier B's subscription", (), V),
    ("supplier", "TagMaster subscription costs USD", "", (), M),
    ("supplier", "subscription costs USD 1,600.00 upfront and USD 20.00 per month.", "", (), V),
    ("supplier", PASSAGES["supplier"], "", (), V),
    ("supplier", PASSAGES["supplier"] + " Free delivery.", "", (), M),
    ("supplier", "upfront and USD 20.00 per month", "", (), V),
    ("supplier", "Upfront and USD 20.00 per month", "", (), M),
    ("supplier", "upfront and USD 20.00 per month", "monthly fee 20.00 USD", (), V),
    ("supplier", "upfront and USD 20.00 per month", "monthly fee 25 USD", (), N),
    ("supplier", "costs USD 1,600.00\u200b upfront", "", (), V),
    ("supplier", "Instal\u00adlation is quoted separately", "", (), V),
    ("supplier", "Installation is quoted separately \u2013 usually", "", (), V),
    # --- ligatures and line breaks ---
    ("ligatures", "The final invoice includes", "", (), V),
    ("ligatures", "The \ufb01nal invoice includes", "", (), V),
    ("ligatures", "The f\u0131nal invoice includes", "", (), M),
    ("ligatures", "includes: - office setup", "", (), V),
    ("ligatures", "includes:\n- office setup and on-site training", "", (), V),
    ("ligatures", "includes: \u2013 office setup", "", (), V),
    ("ligatures", "on-site training (2 days) Payment is due", "", (), V),
    ("ligatures", "on-site training (2 days)\n\nPayment is due", "", (), V),
    ("ligatures", "on\u2011site training", "", (), V),
    ("ligatures", "onsite training (2 days)", "", (), M),
    ("ligatures", "within 30 days of delivery", "payment due in 30 days", (), V),
    ("ligatures", "within 30 days of delivery", "payment due in 60 days", (), N),
    ("ligatures", "within 30 days of delivery", "training takes 2 days and payment 30 days", (), N),
    ("ligatures", "training (2 days) Payment is due within 30 days", "training takes 2 days and payment 30 days", (), V),
    ("ligatures", "late fees are \ufb02at.", "", (), V),
    ("ligatures", "late fees are flat", "", (), V),
    ("ligatures", "late fees are fat", "", (), M),
    ("ligatures", "\ufb02at.", "", (), S),
    ("ligatures", "of\ufb01ce setup", "", (), V),
    ("ligatures", "office setu", "", (), S),
    ("ligatures", "Payment\tis\rdue within 30 days", "", (), V),
    # --- full-width digits and punctuation ---
    ("fullwidth", "保証期間は\uff11\uff12か月です。", "", (), V),
    ("fullwidth", "保証期間は12か月です。", "", (), V),
    ("fullwidth", "月額料金は\uff12\uff0c\uff15\uff10\uff10円\uff08税込\uff09です", "", (), V),
    ("fullwidth", "月額料金は2,500円(税込)です", "", (), V),
    ("fullwidth", "月額料金は2,600円(税込)です", "", (), M),
    ("fullwidth", "月額料金は\uff12\uff0c\uff15\uff10\uff10円\uff08税込\uff09です", "monthly fee 2,500 yen", (), V),
    # "2,500" reads two ways (2500, or 2.5 where "," marks the decimals), so it has no value of its own.
    ("fullwidth", "月額料金は\uff12\uff0c\uff15\uff10\uff10円\uff08税込\uff09です", "monthly fee 2500 yen including tax", (), N),
    ("fullwidth", "月額料金は\uff12\uff0c\uff15\uff10\uff10円\uff08税込\uff09です", "monthly fee 2,500 yen including tax", (), V),
    ("fullwidth", "月額料金は\uff12\uff0c\uff15\uff10\uff10円\uff08税込\uff09です", "monthly fee 25,000 yen", (), N),
    # "warranty" and "months" are quantity-shaped words the quote does not hold, so this translation is missing; the claim in
    # the quote's words is supported by the full-width "１２".
    ("fullwidth", "保証期間は\uff11\uff12か月です。", "warranty 12 months", (), N),
    ("fullwidth", "保証期間は\uff11\uff12か月です。", "保証期間は12か月", (), V),
    ("fullwidth", "保証期間は\uff11\uff12か月です。", "warranty 24 months", (), N),
    ("fullwidth", "保証期間は\uff11\uff12か月", "", (), S),
    ("fullwidth", "保証期間は\uff11\uff12\u30f6月です。", "", (), M),
    ("fullwidth", "月額料金は\uff12\uff0c\uff15\uff10\uff10円\uff08税込\uff09です。", "\uff12\uff0c\uff15\uff10\uff10円", (), V),
    # --- the rupee ---
    ("rupee", "Annual maintenance: \u20b9 45,000", "", (), V),
    ("rupee", "Annual maintenance: \u20b945,000", "", (), M),
    ("rupee", "Annual maintenance: Rs 45,000", "", (), M),
    ("rupee", "Annual maintenance: \u20b9\u00a045,000 (incl. GST)", "", (), V),
    ("rupee", "\u20b9 45,000 (incl. GST) - payable in advance", "", (), V),
    ("rupee", "\u20b9 45,000 (incl. GST) \u2013 payable in advance", "", (), V),
    # "a year" is a numeral its quote does not hold; "Annual" is not read (a documented false reject).
    ("rupee", "Annual maintenance: \u20b9 45,000", "maintenance is \u20b945,000 a year", (), N),
    ("rupee", "Annual maintenance: \u20b9 45,000", "maintenance is \u20b9 4,500 a year", (), N),
    ("rupee", "Annual maintenance: \u20b9 45,000", "maintenance is \u20b9 45,000 for 2 years", (), N),
    ("rupee", "on-site visits within 48 hours.", "visits within 48 hours", (), V),
    ("rupee", "on-site visits within 24 hours.", "", (), M),
    ("rupee", "\u20b9 45,000", "", (), S),
    ("rupee", "(incl. GST)", "", (), S),
    # "45,000" reads two ways.
    ("rupee", "maintenance: \u20b9 45,000 (incl. GST)", "45000 INR", (), N),
    ("rupee", "maintenance: \u20b9 45,000 (incl. GST)", "45,000 INR", (), V),
    # --- the naira ---
    ("naira", "Delivery to Lagos costs \u20a6150,000", "", (), V),
    ("naira", "Delivery to Lagos costs \u20a6 150,000", "", (), M),
    ("naira", "Delivery to Lagos costs N150,000", "", (), M),
    ("naira", "costs \u20a6150,000 and takes 14 working days", "\u20a6150,000, 14 days", (), V),
    ("naira", "costs \u20a6150,000 and takes 14 working days", "\u20a6150,000, 10 days", (), N),
    # "two" is a numeral the quote does not hold.
    ("naira", "takes 14 working days from payment", "two weeks", (), N),
    ("naira", "takes 14 working days from payment", "14 days", (), V),
    ("naira", "takes 14 working days from payment", "14 calendar days, about 2 weeks", (), N),
    ("naira", "\u20a6150,000", "", (), S),
    ("naira", PASSAGES["naira"], "", (), V),
    ("naira", "delivery to Lagos costs \u20a6150,000", "", (), M),
    # --- Polish letters ---
    ("polish", "Dostawa do \u0141odzi w ci\u0105gu 5 dni", "", (), V),
    ("polish", "Dostawa do Lodzi w ciagu 5 dni", "", (), M),
    ("polish", "\u017ar\u00f3d\u0142o zasilania i monta\u017c", "", (), V),
    ("polish", "z\u0301ro\u0301d\u0142o zasilania i montaz\u0307", "", (), V),
    ("polish", "zrodlo zasilania i montaz", "", (), M),
    ("polish", "\u017ar\u00f3d\u0142o zasilania i monta\u017c s\u0105 w cenie 1 200 z\u0142", "1 200 z\u0142", (), V),
    # A space joins "200" to "1": "1 200" is one numeral with no value, so it supports only a claim numeral written "1 200",
    # not 1200.
    ("polish", "\u017ar\u00f3d\u0142o zasilania i monta\u017c s\u0105 w cenie 1 200 z\u0142", "1200 z\u0142", (), N),
    # The quote holds the claim's "1 200" but not its 5: the passage's "5 dni" comes before the quote.
    ("polish", "\u017ar\u00f3d\u0142o zasilania i monta\u017c s\u0105 w cenie 1 200 z\u0142", "w cenie 1 200 z\u0142, dostawa 5 dni", (), N),
    ("polish", "Dostawa do \u0141odzi w ci\u0105gu 5 dni; \u017ar\u00f3d\u0142o", "5 dni", (), V),
    ("polish", "\u017ar\u00f3d\u0142o zasilania", "", (), V),
    ("polish", "\u017ar\u00f3d\u0142o zasil", "", (), V),
    ("polish", "\u017ar\u00f3d\u0142o zasi", "", (), S),
    ("polish", "Dostawa do \u0141odzi w ci\u0105gu 7 dni", "", (), M),
    ("polish", "monta\u017c s\u0105 w cenie 1\u202f200 z\u0142", "", (), V),
    # --- Romanian letters: comma below and cedilla are different letters ---
    ("romanian", "Instalarea se face \u00een Bucure\u0219ti", "", (), V),
    ("romanian", "Instalarea se face \u00een Bucure\u015fti", "", (), M),
    ("romanian", "garan\u021bia este de 24 de luni", "", (), V),
    ("romanian", "garan\u0163ia este de 24 de luni", "", (), M),
    ("romanian", "garantia este de 24 de luni", "", (), M),
    # "warranty" and "months" are quantity-shaped words the quote does not hold; the claim in the quote's words verifies.
    ("romanian", "garan\u021bia este de 24 de luni", "warranty of 24 months", (), N),
    ("romanian", "garan\u021bia este de 24 de luni", "garan\u021bia: 24 de luni", (), V),
    ("romanian", "garan\u021bia este de 24 de luni", "warranty of 36 months", (), N),
    ("romanian", "se face \u00een Bucure\u0219ti, iar garan\u021bia", "", (), V),
    ("romanian", "se face in Bucure\u0219ti", "", (), M),
    ("romanian", "Bucure\u0219ti", "", (), S),
    ("romanian", "Instalarea se face i\u0302n Bucure\u0219ti", "", (), V),
    ("romanian", "de 24 de luni de la livrare.", "24 de luni", (), V),
    # --- German number format ---
    ("german", "der Preis betr\u00e4gt 1.600,00 \u20ac netto", "", (), V),
    ("german", "der Preis betr\u00e4gt 1.600,00 \u20ac netto", "price 1600 EUR net", (), V),
    ("german", "der Preis betr\u00e4gt 1.600,00 \u20ac netto", "price 1,600 EUR", (), V),
    ("german", "der Preis betr\u00e4gt 1.600,00 \u20ac netto", "price 1.6 thousand", (), N),
    # In a claim, "1.600" reads two ways and takes the first convention's reading, 1.6, which the passage's "1.600,00" (1600)
    # does not support.
    ("german", "der Preis betr\u00e4gt 1.600,00 \u20ac netto", "Preis 1.600 \u20ac", (), N),
    ("german", "innerhalb von 10 Werktagen", "10 working days", (), V),
    ("german", "innerhalb von 10 Werktagen", "two weeks (14 days)", (), N),
    ("german", "zzgl. 19 % MwSt.", "19% VAT", (), V),
    ("german", "zzgl. 19% MwSt.", "", (), M),
    ("german", "betr\u00e4gt 1.600,00 \u20ac netto", "1.600,00 \u20ac", (), V),
    ("german", "betragt 1.600,00 \u20ac netto", "", (), M),
    ("german", "betr\u00e4gt 1.600,00 \u20ac netto", "net price is \u20ac 1600.00 plus 19 % VAT", (), N),
    ("german", "betr\u00e4gt 1.600,00 \u20ac netto", "net price is \u20ac 1600.00 plus 19 % VAT", ("vat_calc",), V),
    ("german", "Die Lieferung erfolgt innerhalb von 10 Werktagen", "", (), V),
    # --- accents as combining marks ---
    ("decomposed", "Caf\u00e9 Ren\u00e9 serves", "", (), V),
    ("decomposed", "Cafe\u0301 Rene\u0301 serves", "", (), V),
    ("decomposed", "Cafe Rene serves", "", (), M),
    ("decomposed", "serves cr\u00e8me br\u00fbl\u00e9e for 12.50 EUR", "", (), V),
    ("decomposed", "serves creme brulee for 12.50 EUR", "", (), M),
    ("decomposed", "serves cr\u00e8me br\u00fbl\u00e9e", "a cr\u00e8me br\u00fbl\u00e9e costs 12.50 EUR", (), N),
    ("decomposed", "cr\u00e8me br\u00fbl\u00e9e for 12.50 EUR", "costs 12.5 euros", (), V),
    ("decomposed", "Caf\u00e9 Ren\u00e9 serv", "", (), V),
    ("decomposed", "Caf\u00e9 Ren", "", (), S),
    # The quote stops before the accent the passage puts on its last letter.
    ("decomposed", "Rene\u0301 serves cre", "", (), M),
    ("decomposed", "Ren\u00e9 serves cr\u00e8", "", (), V),
    ("decomposed", "e\u0301 Rene\u0301 serves", "", (), V),
    # The quote starts with an accent, which the passage puts on the letter before it.
    ("decomposed", "\u0301 Rene\u0301 serves cre\u0300me", "", (), M),
    # --- an owner's fact ---
    ("owner", "the landlord wants a 20% increase", "", (), V),
    ("owner", "the landlord wants a 20 % increase", "", (), M),
    ("owner", "the landlord wants a 20% increase", "rent rises 20% from April 1", (), N),
    ("owner", "a 20% increase from April 1.", "rent rises 20% from April 1", (), V),
    ("owner", "Our lease ends in March", "", (), V),
    ("owner", "Our lease ends in May", "", (), M),
    ("owner", "lease ends in March", "the lease ends in month 3", (), N),
    ("owner", "the landlord wants a 30% increase", "", (), M),
    ("owner", "\u2018the landlord wants a 20% increase\u2019", "", (), V),
    ("owner", "\u00abthe landlord wants a 20% increase\u00bb", "", (), V),
    # --- quote lines as the evidence pack renders them ---
    ("quote_lines", "O2 TagMaster subscription - upfront cost - upfront 1,600.00 USD - once", "", (), V),
    ("quote_lines", "upfront 1,600.00 USD - once", "", (), V),
    ("quote_lines", "upfront 1,600.00 USD \u2013 once", "", (), V),
    # The handles O2 and E2 are quantity-shaped words this quote does not hold; the quote of the whole line holds "O2".
    ("quote_lines", "upfront 1,600.00 USD - once", "O2 costs 1,600 upfront (E2)", (), N),
    ("quote_lines", "O2 TagMaster subscription - upfront cost - upfront 1,600.00 USD - once", "O2 costs 1,600 upfront", (), V),
    ("quote_lines", "upfront 1,600.00 USD - once", "O2 costs 1,600 upfront and 20 a month", (), N),
    ("quote_lines", "once O2 TagMaster subscription", "", (), V),
    ("quote_lines", "recurring 20.00 USD - monthly", "20 USD monthly", (), V),
    ("quote_lines", "recurring 25.00 USD - monthly", "", (), M),
    ("quote_lines", "upfront 1,600 USD - once", "", (), M),
    ("quote_lines", "upfront 1600.00 USD - once", "", (), M),
    # --- Korean ---
    ("hangul", "\uc124\uce58\ub294 \uc8fc\ubb38 \ud6c4 14\uc77c \uc774\ub0b4\uc5d0", "", (), V),
    # The same quote with each syllable written as its jamo (NFD).
    ("hangul", unicodedata.normalize("NFD", "\uc124\uce58\ub294 \uc8fc\ubb38 \ud6c4 14\uc77c \uc774\ub0b4\uc5d0"), "", (), V),
    ("hangul", "\uc124\uce58\ub294 \uc8fc\ubb38 \ud6c4 15\uc77c \uc774\ub0b4\uc5d0", "", (), M),
    ("hangul", "\ube44\uc6a9\uc740 120,000\uc6d0\uc785\ub2c8\ub2e4.", "costs 120,000 won", (), V),
    ("hangul", "\ube44\uc6a9\uc740 120,000\uc6d0\uc785\ub2c8\ub2e4.", "costs 12,000 won", (), N),
    ("hangul", "\ube44\uc6a9\uc740 120,000\uc6d0", "", (), V),
    ("hangul", "120,000\uc6d0\uc785\ub2c8\ub2e4", "", (), S),
    # --- format characters ---
    ("invisible", "Support hours: 9-17 (Mon-Fri)", "", (), V),
    ("invisible", "Support hours: 9\u201317 (Mon\u2013Fri)", "", (), V),
    ("invisible", "Support hours: 9 - 17", "", (), M),
    ("invisible", "The fee is installation-inclusive", "", (), V),
    ("invisible", "The fee is instal\u00adlation-inclusive", "", (), V),
    ("invisible", "The fee is installation inclusive", "", (), M),
    ("invisible", "(Mon-Fri) \U0001F44D. The fee", "", (), V),
    # A space joins "555" to "1": "1 555" is one numeral, so 555 is not a numeral of the passage.
    ("invisible", "call +1 555 0100.", "call 555 0100", (), N),
    ("invisible", "call +1 555 0100.", "call +1 555 0100", (), V),
    # "9-17" is one numeral, with no value.
    ("invisible", "Support hours: 9-17", "open 9 to 17", (), N),
    ("invisible", "Support hours: 9-17", "open 9-17", (), V),
    ("invisible", "Support hours: 9-17", "open 9 to 18", (), N),
    ("invisible", "Support hours: 9\u200b-17 (Mon-Fri)", "", (), V),
    # --- numbers found in a cited calculation ---
    ("quote_lines", "upfront 1,600.00 USD - once", "O2's 12-month total is 1,840", ("calc_o2",), V),
    ("quote_lines", "upfront 1,600.00 USD - once", "O2's 12-month total is 1,840", (), N),
    ("quote_lines", "upfront 1,600.00 USD - once", "O2's 12-month total is 1,900", ("calc_o2",), N),
    ("calc", "O1 LabelPro 300 printer: 12-month cost", "LabelPro 300 costs 1,600 over 12 months", (), N),
    # "months" is a quantity-shaped word that neither the quote nor the calculation holds: both write "12-month", whose
    # words are "12" and "month".
    ("calc", "O1 LabelPro 300 printer: 12-month cost", "LabelPro 300 costs 1,600 over 12 months", ("calc",), N),
    ("calc", "O1 LabelPro 300 printer: 12-month cost", "LabelPro 300 costs 1,600 as its 12-month cost", ("calc",), V),
    ("calc", "Within the budget of 2,500.00 USD", "within the 2,500 budget", (), V),
    ("calc", "Within the budget of 2,500.00 USD", "within the 3,000 budget", (), N),
    ("calc", "Within the budget of 2,500.00 USD", "within the 3,000 budget", ("calc", "calc_o2"), N),
    # --- empty, blank and wrong passages ---
    ("supplier", "", "", (), S),
    ("supplier", "            ", "", (), S),
    ("supplier", "\"\"\"\"\"\"\"\"\"\"\"\"\"\"", "", (), S),
    ("supplier", "............", "", (), M),
    ("empty", "USD 1,600.00 upfront", "", (), M),
    ("ligatures", "Supplier B\u2019s \u201cTagMaster\u201d subscription costs USD 1,600.00 upfront", "", (), M),
    ("quote_lines", "costs USD 1,600.00 upfront", "", (), M),
    # --- marks that no precomposed character holds: a quote must keep them ---
    ("hindi", "\u0938\u094d\u0925\u093e\u092a\u0928\u093e \u0936\u0941\u0932\u094d\u0915 4,500 \u0930\u0941\u092a\u092f\u0947 \u0939\u0948", "", (), V),
    ("hindi", "\u0938\u094d\u0925\u093e\u092a\u0928\u093e \u0936\u0941\u0932\u094d\u0915 4,500 \u0930\u0941\u092a\u092f\u0947 \u0939\u0948",
     "installation fee 4,500 rupees", (), V),
    ("hindi", "\u0938\u094d\u0925\u093e\u092a\u0928\u093e \u0936\u0941\u0932\u094d\u0915 4,500 \u0930\u0941\u092a\u092f\u0947 \u0939\u0948",
     "installation fee 5,400 rupees", (), N),
    ("hindi", "\u0921\u093f\u0932\u0940\u0935\u0930\u0940 7 \u0926\u093f\u0928\u094b\u0902 \u092e\u0947\u0902 \u0939\u094b\u0917\u0940", "", (), V),
    ("hindi", "\u0921\u093f\u0932\u0940\u0935\u0930\u0940 7 \u0926\u093f\u0928\u094b\u0902 \u092e\u0947\u0902 \u0939\u094b\u0917\u0940",
     "delivery in 7 days", (), V),
    # The quote stops at the consonant before the passage's vowel sign and anusvara.
    ("hindi", "\u0914\u0930 \u0921\u093f\u0932\u0940\u0935\u0930\u0940 7 \u0926\u093f\u0928", "", (), M),
    ("yoruba", "m\u00e1a d\u00e9 n\u00ed \u1ecdj\u1ecd\u0301 m\u00e9je", "", (), V),
    # The quote stops before the tone mark on the passage's last vowel.
    ("yoruba", "m\u00e1a d\u00e9 n\u00ed \u1ecdj\u1ecd", "", (), M),
    ("yoruba", "ow\u00f3 r\u1eb9\u0300 s\u00ec j\u1eb9\u0301 \u20a625,000", "the price is \u20a625,000", (), V),
    ("yoruba", "ow\u00f3 r\u1eb9\u0300 s\u00ec j\u1eb9\u0301 \u20a625,000", "the price is \u20a652,000", (), N),
    ("yoruba", "owo re si je \u20a625,000", "", (), M),
    # --- a quote that stops or starts inside a numeral supports no number of it ---
    # The quote cuts "1,600.00".
    ("supplier", "costs USD 1,600", "costs 1,600", (), N),
    ("supplier", "costs USD 1,600.00", "costs 1,600", (), V),
    ("half", "The setup fee is USD 1,600", "the setup fee is USD 1,600", (), N),
    # The quote cuts "1,600.50".
    ("half", "The setup fee is USD 1,600", "the setup fee is USD 1,600.50", (), N),
    ("half", "The setup fee is USD 1,600.50", "the setup fee is USD 1,600.50", (), V),
    ("half", "600.50, payable in 3 installments", "600.50 in 3 parts", (), N),
    # The quote cuts "1,600.50".
    ("half", "600.50, payable in 3 installments", "1,600.50 in 3 parts", (), N),
    ("half", "1,600.50, payable in 3 installments", "1,600.50 in 3 parts", (), V),
    ("half", "payable in 3 installments of USD 533", "installments of USD 533", (), N),
    ("half", "payable in 3 installments of USD 533", "", (), V),
    # The quote cuts "533.50".
    ("half", "payable in 3 installments of USD 533", "3 installments of USD 533.50", (), N),
    ("half", "payable in 3 installments of USD 533.50", "3 installments of USD 533.50", (), V),
    # --- how numbers are read ---
    # "1,600" and "1.600" each read two ways, so neither has a value.
    ("numbers", NUMBERS, "1600", (), N),
    ("numbers", NUMBERS, "1,600", (), V),
    ("numbers", NUMBERS, "1,600,000", (), V),
    ("numbers", NUMBERS, "2.5", (), V),
    ("numbers", NUMBERS, "12.99", (), V),
    ("numbers", NUMBERS, "0.6", (), V),
    ("numbers", NUMBERS, "1.6", (), N),
    ("numbers", NUMBERS, "1.600", (), V),
    # "15.12.2026" and "1,2,3" are each one numeral, with no value.
    ("numbers", NUMBERS, "2026", (), N),
    ("numbers", NUMBERS, "15.12.2026", (), V),
    ("numbers", NUMBERS, "3", (), N),
    ("numbers", NUMBERS, "1,2,3", (), V),
    ("numbers", NUMBERS, "300", (), V),
    ("numbers", NUMBERS, "25", (), N),
    ("numbers", NUMBERS, "1600000.5", (), N),
    ("numbers", NUMBERS, "4", (), N),
    ("numbers", NUMBERS, "0.06", (), N),
    # --- amounts written against a currency code (round 1's review) ---
    ("supplier", "costs USD 1,600.00 upfront", "B costs USD1700 upfront", (), N),
    ("supplier", "costs USD 1,600.00 upfront", "B costs USD1600 upfront", (), V),
    ("supplier", "costs USD 1,600.00 upfront", "B costs USD1,600 upfront", (), V),
    ("install", "The installation costs USD 700 and", "installation costs USD1,700", (), N),
    ("install", "The installation costs USD 700 and", "installation costs EUR1.700,00", (), N),
    ("install", "The installation costs USD 700 and", "installation costs USD700", (), V),
    ("glued", "The upfront fee is USD1,600 and", "the upfront fee is 600", (), N),
    ("glued", "The upfront fee is USD1,600 and", "the upfront fee is USD1,600", (), V),
    ("glued", "The upfront fee is USD1,600 and", "the upfront fee is 1,600", (), V),
    # The passage's "1,600" reads two ways, so a claim must write it as the passage does.
    ("glued", "The upfront fee is USD1,600 and", "the upfront fee is 1600", (), N),
    ("glued", "the monthly fee is USD20.", "the monthly fee is 20", (), V),
    ("glued", "the monthly fee is USD20.", "the monthly fee is 2", (), N),
    # --- "." that groups thousands, and "," that marks the decimals ---
    ("german_price", "Der Preis betr\u00e4gt 2.500 \u20ac netto", "the price is 2.5 EUR net", (), N),
    ("german_price", "Der Preis betr\u00e4gt 2.500 \u20ac netto", "the price is 2,500 EUR net", (), N),
    ("german_price", "Der Preis betr\u00e4gt 2.500 \u20ac netto", "the price is 2500 EUR net", (), N),
    ("german_price", "Der Preis betr\u00e4gt 2.500 \u20ac netto", "the price is 2.500 EUR net", (), V),
    ("error_rate", "Die Fehlerquote liegt bei 1,500 %", "an error rate of 1500%", (), N),
    # "an" is a numeral of its own, and the quote holds none.
    ("error_rate", "Die Fehlerquote liegt bei 1,500 %", "an error rate of 1,500 %", (), N),
    ("error_rate", "Die Fehlerquote liegt bei 1,500 %", "the error rate is 1,500 %", (), V),
    # --- spaces and apostrophes that group thousands: one numeral, with no value ---
    ("polish", "w cenie 1\u00a0200 z\u0142", "the price is 200 z\u0142", (), N),
    ("polish", "w cenie 1\u00a0200 z\u0142", "the price is 1 200 z\u0142", (), V),
    ("french", "le prix est de 1\u202f600,00 \u20ac HT", "the price is 600 EUR", (), N),
    ("french", "le prix est de 1\u202f600,00 \u20ac HT", "the price is 1600 EUR", (), N),
    ("french", "le prix est de 1\u202f600,00 \u20ac HT", "the price is 1 600,00 EUR", (), V),
    ("swiss", "Der Preis ist CHF 1'600.00 netto", "the price is CHF 600", (), N),
    ("swiss", "Der Preis ist CHF 1'600.00 netto", "the price is CHF 1'600.00", (), V),
    ("swiss", "oder CHF 1\u2019700.00 brutto", "or CHF 700 gross", (), N),
    ("swiss", "oder CHF 1\u2019700.00 brutto", "or CHF 1\u2019700.00 gross", (), V),
    # --- Indian grouping and Arabic separators ---
    ("indian", "Annual maintenance costs \u20b91,00,000", "maintenance is \u20b91", (), N),
    ("indian", "Annual maintenance costs \u20b91,00,000", "maintenance is 100000 rupees", (), V),
    ("indian", "Annual maintenance costs \u20b91,00,000", "maintenance is \u20b9100,000", (), V),
    ("indian", "Annual maintenance costs \u20b91,00,000", "maintenance is \u20b91,00,000", (), V),
    ("indian", "the system costs \u20b912,50,000 in all", "the system costs 50", (), N),
    ("indian", "the system costs \u20b912,50,000 in all", "the system costs 1,250,000", (), V),
    ("arabic", "In total the price is \u0661\u066c\u0666\u0660\u0660 dirhams", "the price is 600 dirhams", (), N),
    # "\u0661\u066c\u0666\u0660\u0660" holds a character other than a digit, "." or ",", so it has no value of its own.
    ("arabic", "In total the price is \u0661\u066c\u0666\u0660\u0660 dirhams", "the price is 1600 dirhams", (), N),
    ("arabic", "In total the price is \u0661\u066c\u0666\u0660\u0660 dirhams", "the price is 1\u066c600 dirhams", (), V),
    # Digits are compared by value, so Arabic-Indic digits support the same numeral written with ASCII digits.
    ("arabic_comma", "The annual fee is \u0661,\u0666\u0660\u0660 dirhams", "the annual fee is 1,600 dirhams", (), V),
    ("arabic_comma", "The annual fee is \u0661,\u0666\u0660\u0660 dirhams", "the annual fee is 1600 dirhams", (), N),
    ("arabic_comma", "The annual fee is \u0661,\u0666\u0660\u0660 dirhams", "the annual fee is 1,700 dirhams", (), N),
    # --- marks and letters inside a numeral ---
    ("marks", "Each label costs USD .50 extra", "each label costs 50 more", (), N),
    ("marks", "Each label costs USD .50 extra", "each label costs .50 more", (), V),
    ("marks", "the firmware is v2.1.3 and", "firmware 1.3", (), N),
    ("marks", "the firmware is v2.1.3 and", "firmware 2.1.3", (), V),
    ("marks", "v2.1.3 and handles 1.5e3 labels", "it handles 1.5 labels", (), N),
    ("marks", "v2.1.3 and handles 1.5e3 labels", "it handles 1.5e3 labels", (), V),
    ("fractions", "Delivery takes 1/2 day, or", "delivery takes 2 days", (), N),
    ("fractions", "Delivery takes 1/2 day, or", "delivery takes 1/2 day", (), V),
    ("fractions", "or \u00bd day for express orders", "express takes 2 days", (), N),
    ("fractions", "or \u00bd day for express orders", "express takes \u00bd day", (), V),
    ("kwacha", "The setup fee is K1,500 in all", "the setup fee is K150", (), N),
    ("kwacha", "The setup fee is K1,500 in all", "the setup fee is K1,500", (), V),
    # --- dates, a range and a 40-digit amount ---
    ("dates", "The offer is valid until 15.12.2026", "valid until 12.12.2026", (), N),
    ("dates", "The offer is valid until 15.12.2026", "the warranty is 12 months", (), N),
    ("dates", "The offer is valid until 15.12.2026", "valid until 15.12.2026", (), V),
    ("dates", "delivery is due on 2026-12-15.", "delivery in 2026", (), N),
    ("dates", "delivery is due on 2026-12-15.", "delivery on 2026-12-15", (), V),
    ("cjk_date", "\u7d0d\u671f\u306f2026\u5e7412\u670815\u65e5\u3067\u3059", "the warranty is 12 months", (), N),
    ("cjk_date", "\u7d0d\u671f\u306f2026\u5e7412\u670815\u65e5\u3067\u3059", "due on 2026\u5e7412\u670815\u65e5", (), V),
    # "warranty" and "months" are quantity-shaped words the quote does not hold; the claim in the quote's words verifies.
    ("cjk_date", "\u3067\u3059\u3002\u4fdd\u8a3c\u306f12\u304b\u6708\u3067\u3059\u3002", "the warranty is 12 months", (), N),
    ("cjk_date", "\u3067\u3059\u3002\u4fdd\u8a3c\u306f12\u304b\u6708\u3067\u3059\u3002", "\u4fdd\u8a3c\u306f12\u304b\u6708", (), V),
    ("range", "Delivery takes 6\u20138 weeks", "delivery takes 8 weeks", (), N),
    ("range", "Delivery takes 6\u20138 weeks", "delivery takes 6-8 weeks", (), V),
    # A sign before a numeral is not read.
    ("discount", "A discount of -20% applies", "a 20% discount", (), V),
    ("discount", "A discount of -20% applies", "a 25% discount", (), N),
    # The "." before "1,600" is part of the numeral ".1,600", which has no value.
    ("rs_dot", "Annual maintenance costs Rs.1,600", "maintenance is Rs 1,600", (), N),
    ("rs_dot", "Annual maintenance costs Rs.1,600", "maintenance is Rs.1,600", (), V),
    ("long", PASSAGES["long"], "the total is 1234567890123456789012345678901234567891 units", (), N),
    ("long", PASSAGES["long"], "the total is 1234567890123456789012345678901234567890 units", (), V),
    ("long", PASSAGES["long"], "the total is 1,234,567,890,123,456,789,012,345,678,901,234,567,890 units", (), V),
    # --- numbers written in words (round 3's review) ---
    ("words", "within two weeks of the order", "installation takes two weeks", (), V),
    ("words", "within two weeks of the order", "installation takes Two weeks", (), V),
    # A number word has no value: "two" supports only "two", in any case.
    ("words", "within two weeks of the order", "installation takes 2 weeks", (), N),
    ("words", "within two weeks of the order", "installation takes ten days", (), N),
    ("words", "within two weeks of the order", "installation takes three weeks", (), N),
    ("words", "within two weeks of the order", "installation takes two weeks and costs 1,600", ("calc",), V),
    ("words", "within two weeks of the order", "installation takes two weeks and costs nine hundred", ("calc",), N),
    # "a twenty-four month" is one number word, which the quote does not hold.
    ("words", "the warranty runs for twenty-four months", "a twenty-four month warranty", (), N),
    ("words", "the warranty runs for twenty-four months", "the warranty runs for twenty-four months", (), V),
    # "twenty four" is written otherwise than "twenty-four", and "twenty" and "four" are parts of it.
    ("words", "the warranty runs for twenty-four months", "a twenty four month warranty", (), N),
    ("words", "the warranty runs for twenty-four months", "a twenty month warranty", (), N),
    ("words", "the warranty runs for twenty-four months", "a four month warranty", (), N),
    ("words", "the warranty runs for twenty-four months", "a 24-month warranty", (), N),
    ("words", "support visits happen twice a year", "support visits twice a year", (), V),
    ("words", "support visits happen twice a year", "support visits once a year", (), N),
    ("words", "support visits happen twice a year", "two support visits a year", (), N),
    ("naira", "takes 14 working days from payment", "Cobalt delivers in ten days", (), N),
    ("naira", "takes 14 working days from payment", "fourteen working days", (), N),
    ("supplier", "costs USD 1,600.00 upfront", "B costs nine hundred dollars upfront", (), N),
    ("supplier", "costs USD 1,600.00 upfront", "B costs one thousand six hundred dollars upfront", (), N),
    ("retention", "Deletes records after two years.", "O2 keeps records for seven years", (), N),
    # The handle O2 is a quantity-shaped word the quote does not hold.
    ("retention", "Deletes records after two years.", "O2 deletes records after two years", (), N),
    ("retention", "Deletes records after two years.", "it deletes records after two years", (), V),
    ("retention", "Deletes records after two years.", "O2 deletes records after 2 years", (), N),
    ("locations", "Supports only one shop location.", "O1 supports two shop locations", (), N),
    # The handle O1 is a quantity-shaped word the quote does not hold.
    ("locations", "Supports only one shop location.", "O1 supports one shop location", (), N),
    ("locations", "Supports only one shop location.", "it supports one shop location", (), V),
    # --- scale words, suffixes and scale characters: "2 million", "15k" and "15\u4e07" are each one numeral, with no value ---
    ("scale", "is worth USD 2 million over three years", "it is worth USD 2", (), N),
    ("scale", "is worth USD 2 million over three years", "it is worth USD 2 Million", (), V),
    ("scale", "is worth USD 2 million over three years", "it is worth USD 2,000,000", (), N),
    ("scale", "is worth USD 2 million over three years", "it is worth USD two million", (), N),
    ("scale", "is worth USD 2 million over three years", "it runs over 3 years", (), N),
    ("scale", "with a USD 15k setup fee", "a USD 15 setup fee", (), N),
    ("scale", "with a USD 15k setup fee", "a USD 15K setup fee", (), V),
    ("scale", "with a USD 15k setup fee", "a USD 15,000 setup fee", (), N),
    ("scale", "a minimum of two hundred and fifty units", "a minimum of fifty units", (), N),
    ("scale", "a minimum of two hundred and fifty units", "a minimum of two hundred units", (), N),
    ("scale", "a minimum of two hundred and fifty units", "a minimum of two hundred and fifty units", (), V),
    ("point", "is worth one point five million dollars", "it is worth five million dollars", (), N),
    ("point", "is worth one point five million dollars", "it is worth one point five million dollars", (), V),
    ("cjk_scale", "\u6708\u984d\u306f1.5\u4e07\u5186\u3001\u521d\u671f\u8cbb\u7528\u306f3\u5343\u5186\u3067\u3059", "the monthly fee is 1.5 yen", (), N),
    ("cjk_scale", "\u6708\u984d\u306f1.5\u4e07\u5186\u3001\u521d\u671f\u8cbb\u7528\u306f3\u5343\u5186\u3067\u3059", "the monthly fee is 1.5\u4e07\u5186", (),
     V),
    ("cjk_scale", "\u6708\u984d\u306f1.5\u4e07\u5186\u3001\u521d\u671f\u8cbb\u7528\u306f3\u5343\u5186\u3067\u3059", "the setup fee is 3 yen", (), N),
    ("hangul_scale", "\uc6d4 \uc774\uc6a9\ub8cc\ub294 15\ub9cc\uc6d0\uc785\ub2c8\ub2e4", "the monthly fee is 15 won", (), N),
    ("hangul_scale", "\uc6d4 \uc774\uc6a9\ub8cc\ub294 15\ub9cc\uc6d0\uc785\ub2c8\ub2e4", "the monthly fee is 15\ub9cc\uc6d0", (), V),
    ("lakh", "costs \u20b91.5 lakh in all", "it costs \u20b91.5 in all", (), N),
    ("lakh", "costs \u20b91.5 lakh in all", "it costs \u20b91.5 lakh", (), V),
    ("lakh", "costs \u20b91.5 lakh in all", "it costs 150,000 rupees", (), N),
    # The handle O2 is a quantity-shaped word the quote does not hold.
    ("quote_lines", "upfront 1,600.00 USD - once", "O2 pays 1,600 once", (), N),
    ("quote_lines", "upfront 1,600.00 USD - once", "it pays 1,600 once", (), V),
    ("quote_lines", "upfront 1,600.00 USD - once", "O2 pays 1,600 twice", (), N),
    # --- halves, and groups of words joined by a comma: each phrase is one numeral ---
    ("halves", "Training takes one and a half days", "training takes one day", (), N),
    ("halves", "Training takes one and a half days", "training takes one and a half days", (), V),
    ("halves", "Training takes one and a half days", "training takes 1.5 days", (), N),
    ("halves", "Training takes one and a half days", "training takes half a day", (), N),
    ("halves", "delivery takes 2 and a half weeks", "delivery takes 2 weeks", (), N),
    ("halves", "delivery takes 2 and a half weeks", "delivery takes 2 and a half weeks", (), V),
    ("halves", "the deal is worth half a million dollars", "the deal is worth a million dollars", (), N),
    ("halves", "the deal is worth half a million dollars", "the deal is worth half a million dollars", (), V),
    ("spelled", "is worth one million, two hundred thousand dollars", "it is worth two hundred thousand dollars", (), N),
    ("spelled", "is worth one million, two hundred thousand dollars", "it is worth one million, two hundred thousand dollars", (), V),
    # --- round 4's review: ordinals, fractions, multiples, groups and "a" or "an" with a unit of time, each read whole ---
    ("lead", "Cobalt delivers within 14 days of the order", "Cobalt delivers within a week", (), N),
    ("lead", "Cobalt delivers within 14 days of the order", "Cobalt delivers within a fortnight", (), N),
    ("lead", "Cobalt delivers within 14 days of the order", "Cobalt delivers within 14 days", (), V),
    ("warranty6", "The warranty runs for 6 months from delivery", "The warranty runs for a year", (), N),
    ("warranty6", "The warranty runs for 6 months from delivery", "The warranty runs for half a year", (), N),
    ("warranty6", "The warranty runs for 6 months from delivery", "The warranty runs for 6 months", (), V),
    ("tier", "licence fee is USD 1,200 and support is included", "The first-year licence fee is USD 1,200", (), N),
    ("tier", "The second-year licence fee is USD 1,200", "The first-year licence fee is USD 1,200", (), N),
    ("tier", "The second-year licence fee is USD 1,200", "The 2nd-year licence fee is USD 1,200", (), N),
    ("tier", "The second-year licence fee is USD 1,200", "The second-year licence fee is USD 1,200", (), V),
    ("booking", "Installation is booked for the twenty-third of March", "Installation is booked for the twenty-first of March", (), N),
    ("booking", "Installation is booked for the twenty-third of March", "Installation is booked for the twenty of March", (), N),
    ("booking", "Installation is booked for the twenty-third of March", "Installation is booked for the 23rd of March", (), N),
    ("booking", "Installation is booked for the twenty-third of March", "Installation is booked for the twenty-third of March", (), V),
    ("shops", "Amber supports three shop locations on the standard plan", "Amber supports a single shop location", (), N),
    ("shops", "Amber supports three shop locations on the standard plan", "Amber supports a pair of shop locations", (), N),
    ("shops", "Amber supports three shop locations on the standard plan", "Amber supports three shop locations", (), V),
    ("half_fee", "Half of the fee is due on signing", "A third of the fee is due on signing", (), N),
    ("half_fee", "Half of the fee is due on signing", "A quarter of the fee is due on signing", (), N),
    ("half_fee", "Half of the fee is due on signing", "half of the fee is due on signing", (), V),
    # The restated twins of the "a month" and "a year" pairs above.
    ("supplier", "costs USD 1,600.00 upfront and USD 20.00 per month", "B costs USD 1,600 upfront and USD 20 per month", (), V),
    ("rupee", "Annual maintenance: \u20b9 45,000", "annual maintenance is \u20b945,000", (), V),
    ("articles", "Cobalt delivers within a working day", "Cobalt delivers within a working day", (), V),
    ("articles", "Cobalt delivers within a working day", "Cobalt delivers within a day", (), N),
    ("articles", "Cobalt delivers within a working day", "Cobalt delivers within one working day", (), N),
    ("articles", "the warranty runs for a year", "the warranty runs for a year", (), V),
    ("articles", "the warranty runs for a year", "the warranty runs for a month", (), N),
    ("articles", "a technician visits once a month", "a technician visits once a month", (), V),
    ("articles", "a technician visits once a month", "a technician visits once a week", (), N),
    ("articles", "a technician visits once a month", "a technician visits twice a month", (), N),
    ("ordinals", "The first-year fee is USD 900", "the first-year fee is USD 900", (), V),
    ("ordinals", "The first-year fee is USD 900", "the second-year fee is USD 900", (), N),
    ("ordinals", "the twenty-first licence is free", "the twenty-first licence is free", (), V),
    ("ordinals", "the twenty-first licence is free", "the twenty-second licence is free", (), N),
    ("ordinals", "the 2nd site pays half", "the 2nd site pays half", (), V),
    ("ordinals", "the 2nd site pays half", "the second site pays half", (), N),
    ("ordinals", "the 2nd site pays half", "the 2 site pays half", (), N),
    ("fraction_words", "Two thirds of the fee is due on signing", "two thirds of the fee is due on signing", (), V),
    ("fraction_words", "Two thirds of the fee is due on signing", "a third of the fee is due on signing", (), N),
    ("fraction_words", "Two thirds of the fee is due on signing", "two of the fee is due on signing", (), N),
    ("fraction_words", "and a quarter on delivery", "a quarter is due on delivery", (), V),
    ("fraction_words", "and a quarter on delivery", "half is due on delivery", (), N),
    ("multiples", "Amber supports a single shop location", "Amber supports a single shop location", (), V),
    ("multiples", "its fee doubled after a year", "its fee tripled after a year", (), N),
    ("multiples", "its fee doubled after a year", "its fee doubled after a year", (), V),
    ("multiples", "and usage grew tenfold", "usage grew tenfold", (), V),
    ("multiples", "and usage grew tenfold", "usage grew twofold", (), N),
    ("multiples", "and usage grew tenfold", "usage grew 10-fold", (), N),
    ("groups", "The kit holds a pair of printers", "the kit holds a pair of printers", (), V),
    ("groups", "The kit holds a pair of printers", "the kit holds a couple of printers", (), N),
    ("groups", "The kit holds a pair of printers", "the kit holds two printers", (), N),
    ("groups", "and a dozen rolls of labels", "a dozen rolls of labels", (), V),
    ("groups", "and a dozen rolls of labels", "two dozen rolls of labels", (), N),
    ("scale_space", "The contract is worth USD 2 M", "the contract is worth USD 2", (), N),
    ("scale_space", "The contract is worth USD 2 M", "the contract is worth USD 2 M", (), V),
    ("scale_space", "the setup fee is USD 15 k", "the setup fee is USD 15", (), N),
    ("scale_space", "the setup fee is USD 15 k", "the setup fee is USD 15k", (), N),
    # --- the fail-closed rules: a word that states an indefinite number, or a CJK numeral, is never verified ---
    ("vague", "Cobalt delivers within a few days of the order", "Cobalt delivers within a few days", (), N),
    ("vague", "Amber supports several shop locations", "Amber supports several shop locations", (), N),
    ("lead", "Cobalt delivers within 14 days of the order", "Cobalt delivers within a few days", (), N),
    ("lead", "Cobalt delivers within 14 days of the order", "Cobalt delivers within several days", (), N),
    ("shops", "Amber supports three shop locations on the standard plan", "Amber supports many shop locations", (), N),
    ("shops", "Amber supports three shop locations on the standard plan", "Amber supports twenty-odd shop locations", (), N),
    ("kanji", PASSAGES["kanji"], "the warranty is 12 months", (), N),
    ("kanji", PASSAGES["kanji"],
     "\u4fdd\u8a3c\u671f\u9593\u306f\u5341\u4e8c\u304b\u6708", (), N),
    # --- quantifiers, "a" or "an" on its own, Roman numerals, percentages, letters after digits and scale abbreviations ---
    ("shops", "Amber supports three shop locations on the standard plan", "Amber supports both shop locations", (), N),
    ("shops", "Amber supports three shop locations on the standard plan", "Amber supports dual shop locations", (), N),
    ("shops", "Amber supports three shop locations on the standard plan", "Amber supports tens of shop locations", (), N),
    ("printers", "The kit holds three printers on the standard plan", "the kit holds a printer", (), N),
    ("printers", "The kit holds three printers on the standard plan", "the kit holds three printers", (), V),
    ("install", "The installation costs USD 700 and", "there is no installation fee", (), N),
    ("install", "The installation costs USD 700 and", "the installation costs nothing", (), N),
    ("tier3", "Support is offered at Tier III on the standard plan", "support is offered at Tier II", (), N),
    ("tier3", "Support is offered at Tier III on the standard plan", "support is offered at Tier III", (), V),
    ("tier3", "Support is offered at Tier III on the standard plan", "support is offered at tier iii", (), V),
    ("discount_usd", "A discount of USD 20 applies to the first order", "a 20% discount applies", (), N),
    ("discount_usd", "A discount of USD 20 applies to the first order", "a 20 percent discount applies", (), N),
    ("discount_usd", "A discount of USD 20 applies to the first order", "a discount of USD 20 applies", (), V),
    ("percent", "A discount of 20% applies to the first order", "a 20 percent discount applies", (), V),
    ("percent", "A discount of 20% applies to the first order", "a discount of 20 applies", (), N),
    ("percent", "and VAT is 19 percent", "VAT is 19 %", (), V),
    ("abbreviations", "The contract is worth USD 2MM", "the contract is worth USD 2", (), N),
    ("abbreviations", "The contract is worth USD 2MM", "the contract is worth USD 2MM", (), V),
    ("abbreviations", "the fit-out USD 2 mln and the deposit 2 grand", "the fit-out is USD 2 and the deposit 2", (), N),
    ("abbreviations", "the fit-out USD 2 mln and the deposit 2 grand", "the fit-out is USD 2 mln and the deposit 2 grand", (), V),
    # --- quantity-shaped words: each needs the same word, letter case included, in the quote or a cited calculation ---
    ("shaped", "The trial lasts fourty days", "the trial lasts fourty days", (), V),
    ("lead", "Cobalt delivers within 14 days of the order", "Cobalt delivers within fourty days", (), N),
    ("naira", "takes 14 working days from payment", "Cobalt delivers in twentyfive days", (), N),
    ("naira", "takes 14 working days from payment", "Cobalt delivers in twenty_five days", (), N),
    ("shaped", "twentyfive sites are covered", "twentyfive sites are covered", (), V),
    ("shaped", "usage grew manyfold", "usage grew manyfold", (), V),
    ("shops", "Amber supports three shop locations on the standard plan", "Amber supports manyfold shop locations", (), N),
    ("shaped", "each label is octuple-checked", "each label is octuple-checked", (), V),
    ("printers", "The kit holds three printers on the standard plan", "the kit holds octuple printers", (), N),
    ("users", "Amber supports 3 users on the standard plan", "Amber supports zillions of users", (), N),
    ("users_zillions", "Amber supports zillions of users", "Amber supports zillions of users", (), V),
    # "Warranty" is not "warranty", and "months" is not the "month" of "12-month".
    ("shaped", "the 12-month warranty is included", "Warranty: 12 months", (), N),
    ("shaped", "the 12-month warranty is included", "the 12-month warranty is included", (), V),
    # A word that only a cited calculation holds.
    ("lead", "Cobalt delivers within 14 days of the order", "Cobalt delivers within 14 days, after fourty days of trial", (), N),
    ("lead", "Cobalt delivers within 14 days of the order", "Cobalt delivers within 14 days, after fourty days of trial", ("trial_calc",), V),
    # The "month" of "a month": a word of the quote inside one of its numerals.
    ("monthly_licence", "The licence costs USD 20 a month", "the licence costs USD 20 per month", (), V),
    # A word of the passage outside the quote, and a word the quote cuts.
    ("shaped", "usage grew manyfold, each label", "the trial lasts fourty days", (), N),
    ("folded", "The plan gives fourtyfold units", "the plan gives fourtyfold units", (), V),
    ("folded", "The plan gives fourty", "the plan gives fourty", (), N),
    ("folded", "tyfold units in all", "tyfold units", (), N),
    # "TY0" holds the words "TY" and "0", in the quote as in the claim.
    ("shaped", "the kit is model TY0", "the kit is model TY0", (), V),
    # A handle used as a currency: "K12" is a quantity-shaped word the quote does not hold.
    ("kwacha_unit", "Costs are K10 per unit", "costs are K12 per unit", (), N),
    ("kwacha_unit", "Costs are K10 per unit", "costs are K10 per unit", (), V),
    # --- round 5's review: scale abbreviations after digits, on both sides ---
    ("worth", "The contract is worth PLN 2 per seat each month", "The contract is worth 2 Millionen", (), N),
    ("worth", "The contract is worth PLN 2 per seat each month", "The contract is worth PLN 2 mld", (), N),
    ("worth", "The contract is worth PLN 2 per seat each month", "The contract is worth USD 2 bill", (), N),
    ("worth", "The contract is worth PLN 2 per seat each month", "The contract is worth 2 Tsd. EUR", (), N),
    ("worth", "The contract is worth PLN 2 per seat each month", "the contract is worth PLN 2 per seat", (), V),
    ("abbreviated", "The contract is worth PLN 2 Millionen", "the contract is worth PLN 2", (), N),
    ("abbreviated", "The contract is worth PLN 2 Millionen", "the contract is worth PLN 2 Millionen", (), V),
    ("abbreviated", "the fit-out EUR 15 Tsd. and the deposit PLN 3 mld", "the fit-out is EUR 15 and the deposit PLN 3", (), N),
    ("abbreviated", "the fit-out EUR 15 Tsd. and the deposit PLN 3 mld", "the fit-out is EUR 15 Tsd. and the deposit PLN 3 mld", (), V),
    # --- a Roman numeral character makes a claim unverifiable, even when the quote holds it ---
    ("tier3", "Support is offered at Tier III on the standard plan", "support is offered at Tier \u2162", (), N),
    ("tier_roman", "Support is offered at Tier \u2162 on the standard plan", "support is offered at Tier \u2162", (), N),
    ("tier_roman", "Support is offered at Tier \u2162 on the standard plan", "support is offered at Tier III", (), V),
)
