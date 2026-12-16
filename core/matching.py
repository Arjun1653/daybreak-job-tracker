import re
from calendar import month_name


TECH = re.compile(r"\b(softwar\w*|sde|swe|engineer\w*|developer|backend|frontend|full.?stack|devops|ml|ai|machine learning|data scien\w*|computer vision|mobile|flutter|programmer|technical program|technical project)\b", re.I)
INTERN = re.compile(r"\bintern(?:s|ship)?\b", re.I)
FRESHER = re.compile(
    r"\b(freshers?(?!\s+who joined)|new grad\w*|graduate trainee|entry.level|campus hire|recent graduate|"
    r"no (?:prior |professional |work )*experience|0\s*(?:(?:[-–—]|to)\s*\d+\s*)?(?:years?|yrs?)\s+(?:of |in ))\b",
    re.I,
)
TENURE = re.compile(r"\b(\d{1,2})(?:\s*(?:[-–—]|to)\s*\d{1,2})?\s*\+?\s*(years?|yrs?|months?)\b", re.I)
WORK = re.compile(
    r"\s+(?:(?:of |in |on |with )?(?:[\w-]+\s+){0,4}experience\b|"
    r"(?:building|developing|designing|deploying|writing|managing|working|coding|programming|implementing)\b|"
    r"(?:as (?:an? )?|(?:of|in|on|with) (?:a |the )?)(?:software|engineering|product|technical|data|ml|ai|"
    r"backend|frontend|full.stack|python|java|industry|development|production|devops|support|professional)\b)", re.I)
NON_BASE = r"(?:bonus|allowance|benefits?|incentives?|reimbursement|fee|equity|joining bonus)"
CONDITIONAL = r"(?:up\s*to|performance[- ](?:based|linked)|milestone[- ]based|variable|ctc|estimated|total compensation|including (?:bonus|incentives?))"
NUMBER = r"\d+(?:,\d+)*(?:\.\d+)?"
PAY = re.compile(
    r"(?<![\w.,])(?:(?P<monthly>monthly stipend)\s*(?:of|:)?\s*)?(?P<ceiling>up to\s+)?"
    rf"(?P<currency>₹|inr\b|rs\.?)?\s*(?P<low>{NUMBER})(?:\s*(?P<scale>k|lakhs?|lacs?)\b)?"
    rf"(?:\s*(?:[-–—]|to)\s*(?:₹|inr|rs\.?)?\s*(?P<high>{NUMBER})(?:\s*(?P<highscale>k|lakhs?|lacs?)\b)?)?"
    r"(?:\s*(?P<period>lpa\b|(?:/\s*|per\s+|a\s+)(?:month|year|annum)\b|monthly\b|annually\b))?"
    r"(?!\w|[.,]\d)", re.I)


def pay_quotes(text, internship):
    """Map comparable INR ranges to their source text, retaining distinct ranges."""
    quotes = {}
    for m in PAY.finditer(text):
        if not (m["period"] or m["monthly"]):
            continue
        period = (m["period"] or "per month").lower()
        monthly = "month" in period
        if monthly != internship or (not m["currency"] and period != "lpa"):
            continue
        def amount(number, scale):
            factor = 100000 if period == "lpa" or (scale or "").lower().startswith("l") else 1000 if scale else 1
            return float(number.replace(",", "")) * factor
        low = amount(m["low"], m["scale"] or m["highscale"])
        high = amount(m["high"] or m["low"], m["highscale"] or m["scale"])
        prefix = text[max(0, m.start()-55):m.start()].lower()
        suffix = text[m.end():m.end()+55].lower()
        if not m["currency"] and re.search(r"(?:[$€£]|\b(?:usd|eur|gbp|cad|aud|sgd))\s*$", prefix):
            continue
        if re.search(rf"\b{NON_BASE}(?:\s+of)?\W*$", prefix):
            continue
        if re.match(rf"[\s,(–-]*(?:in |as )?{NON_BASE}\b", suffix):
            continue
        if high < low:
            continue
        if (m["ceiling"] or re.search(rf"\b{CONDITIONAL}\b[^.;\n]{{0,36}}$", prefix)
                or re.match(rf"[\s,(–-]*(?:is |is a |based on )?{CONDITIONAL}\b", suffix)):
            low = 0
        quotes.setdefault((low, high), m.group().strip())
    return quotes


def pay_bounds(text, internship):
    quotes = pay_quotes(text, internship)
    if len(quotes) == 1:
        bounds, label = next(iter(quotes.items()))
        return (*bounds, label)


def posting_pay(post, internship):
    quotes = pay_quotes(post.description, internship)
    quotes.update(pay_quotes(post.compensation, internship))
    return quotes


def experience_terms(post):
    """Yield minimum months and whether each requirement is explicitly optional."""
    if post.experience_months is not None:
        yield post.experience_months, False
    for text, is_title in ((post.title.lower(), True), (post.description.lower(), False)):
        for match in TENURE.finditer(text):
            before = re.split(r"[.;\n]", text[max(0, match.start()-65):match.start()])[-1]
            after = re.split(r"[.;\n]", text[match.end():match.end()+90])[0]
            if not (WORK.match(after) or re.search(r"\bexperience(?: required)?\s*[:–-]?\s*$", before)
                    or (is_title and not match[2].startswith("month"))):
                continue
            if re.search(r"\b(?:our team|company|combined|we have|founded)\b", before):
                continue
            preferred = (re.search(r"\b(?:preferred|preferably|nice.to.have|bonus|optional)\b", before)
                         or re.search(r"\b(?:preferred|a plus|optional|nice.to.have|not required)\b", after))
            required = (re.search(r"\b(?:minimum|at least|must have|required)\b", before)
                        or re.search(r"(?<!not )\b(?:required|mandatory)\b", after))
            yield int(match[1]) * (1 if match[2].startswith("month") else 12), bool(preferred and not required)


def evaluate(post, prefs, skills=()):
    title, body = post.title.lower(), post.description.lower()
    internship = bool(INTERN.search(title + " " + post.employment.lower()))
    reject, unknown, positives = [], [], []
    score = 35
    if re.search(r"\b(marketing|sales|business development)\b", title) and not re.search(r"\b(engineer|developer)\b", title):
        reject.append("Commercial role outside technical search")
    if not TECH.search(title):
        if internship and re.search(r"^(?:summer |winter )?(?:intern|internship)$", title.strip()) and TECH.search(body):
            unknown.append("Confirm technical role from description")
        else:
            reject.append("Outside technical role scope")
    if re.search(r"\b(senior|sr\.?|staff|principal|director|head|lead|manager|sales|account executive)\b", title) and not internship:
        reject.append("Experienced or non-target role title")
    if not internship and re.search(r"\b(?:sde|swe|engineer|data scientist|developer)(?: infra)?\s*[- ]?\s*(?:[2-9]|ii|iii|iv)\b", title):
        reject.append("Above entry-level engineering grade")
    if not internship and re.search(r"\b(contract|part.time|temporary|freelance)\b", post.employment, re.I):
        reject.append("Outside full-time role scope")
    if re.search(r"\b(?:registration|training|application|recruitment)\s+fee\s+(?:of|required|payable)", body):
        reject.append("Applicant fee")
    if post.review_note:
        unknown.append(post.review_note)
    if re.search(r"\b(?:service bond|service lock-in|repayment penalty)\b", body):
        unknown.append("Review bond or repayment terms")

    loc = post.location.lower().replace("bangalore", "bengaluru")
    cities = prefs["onsite_or_hybrid_cities_ranked"]
    city = next((c for c in cities if re.search(r"\b"+re.escape(c.lower())+r"\b", loc)), None)
    remote = bool(re.search(r"\bremote\b", loc))
    if city:
        score += len(cities) - cities.index(city)
        positives.append("Location: " + city)
    elif remote and prefs["remote_from_india"] and re.search(r"\b(india|worldwide|anywhere|global)\b", loc):
        positives.append("Remote location: " + post.location)
        score += len(cities)
    elif loc.strip(" ,") in {"", "india", "remote", "india, hybrid", "india, on-site"} or (remote and "apac" in loc):
        unknown.append("Confirm city or remote eligibility from India")
    else:
        reject.append("Outside permitted locations: " + post.location)

    terms = list(experience_terms(post))
    required = max((n for n, optional in terms if not optional), default=0)
    if required > prefs["professional_experience_months"]:
        reject.append(f"Requires {required} months of experience")
    elif any(n > prefs["professional_experience_months"] for n, optional in terms if optional):
        unknown.append("Check whether stated experience is mandatory")
    elif not internship and not terms and not FRESHER.search(title + " " + body):
        unknown.append("Zero-experience eligibility unspecified")
    elif not internship:
        positives.append("Meets stated experience level")
        score += 6
    if re.search(r"\b(?:ph\.?d|doctoral|postdoctoral)\b", title):
        reject.append("Doctoral role")
    grad = re.search(r"\b20\d{2}\b", prefs.get("expected_graduation", ""))
    batches = re.findall(r"\b(?:class of|batch of|graduating in)\s+(20\d{2})\b", body)
    if grad and batches and grad.group() not in batches:
        unknown.append("Check graduation cohort: " + ", ".join(batches))

    if internship and re.search(r"\bunpaid\b", title + " " + re.sub(r"\bunpaid (?:leave|time off)\b", "", body)):
        reject.append("Advertised as unpaid")
    quotes = posting_pay(post, internship)
    if len(quotes) > 1:
        unknown.append("Conflicting pay figures · " + " / ".join(list(quotes.values())[:3]))
    elif quotes:
        (low, high), label = next(iter(quotes.items()))
        threshold = (prefs["internship"]["minimum_monthly_inr"] if internship else prefs["full_time"]["annual_inr_must_exceed"])
        def qualifies(value):
            return value >= threshold if internship else value > threshold
        if not qualifies(high):
            reject.append("Below compensation cutoff: " + label)
        elif low == 0:
            unknown.append("Guaranteed pay unconfirmed · " + label)
        elif not qualifies(low):
            unknown.append("Pay range crosses cutoff: " + label)
        elif post.review_note:
            unknown.append("Indexed pay: " + label)
        else:
            positives.append("Advertised pay: " + label)
            score += min(40, round(20 * low / threshold))
            if not internship and low > prefs["full_time"]["annual_inr_prefer_above"]:
                score += 5
    else:
        unknown.append("Comparable INR compensation unverified")
    if internship:
        year, month = prefs["internship"]["preferred_end_month"].split("-")
        if re.search(r"\b(?:until|through|ends?(?:\s+in)?|to|[-–])\s+" + month_name[int(month)].lower() + r"\s+" + year, body):
            score += 10
            positives.append("Ends in preferred month")
    overlap = sorted({s for s in skills if len(s) > 1 and re.search(
        r"(?<!\w)" + re.escape(s.lower()) + r"(?!\w)", title + " " + body)})
    if overlap:
        positives.append("Profile skill overlap: " + ", ".join(overlap[:8]))
        score += min(8, len(overlap))
    return dict(internship=internship, status="skip" if reject else "review" if unknown else "match",
                score=min(100, score), reasons=reject + unknown + positives)
