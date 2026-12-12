import re
from calendar import month_name


TECH = re.compile(r"\b(softwar\w*|sde|swe|engineer\w*|developer|backend|frontend|full.?stack|devops|ml|ai|machine learning|data scien\w*|computer vision|mobile|flutter|programmer|technical program|technical project)\b", re.I)
INTERN = re.compile(r"\bintern(?:s|ship)?\b", re.I)
FRESHER = re.compile(r"\b(fresher\w*|new grad\w*|graduate trainee|entry.level|campus hire|recent graduate|no (?:prior )?experience|0\s*(?:[-–+]|to|years?))\b", re.I)
NUMBER = r"\d[\d,]*(?:\.\d+)?"
PAY = re.compile(
    rf"(?P<currency>₹|inr\b|rs\.?)?\s*(?P<low>{NUMBER})\s*(?P<scale>k|lakhs?|lacs?)?"
    rf"(?:\s*(?:[-–—]|to)\s*(?:₹|inr|rs\.?)?\s*(?P<high>{NUMBER})\s*(?P<highscale>k|lakhs?|lacs?)?)?"
    r"\s*(?P<period>lpa\b|(?:/\s*|per\s+|a\s+)(?:month|year|annum)\b|monthly\b|annually\b)", re.I)


def pay_bounds(text, internship):
    """Comparable INR quotes only. Ambiguous quotes remain in review."""
    quotes = []
    # Some employers put the unit before the amount ("monthly stipend of INR 30,000").
    text = re.sub(
        rf"\bmonthly stipend\s*(?:of|:)?\s*((?:up to\s+)?(?:₹|INR|Rs\.?)\s*{NUMBER}\s*k?"
        rf"(?:\s*[-–—]\s*(?:₹|INR|Rs\.?)?\s*{NUMBER}\s*k?)?)(?![\w\d,])",
        lambda m: m[1].strip() + " per month", text, flags=re.I)
    for m in PAY.finditer(text):
        period = m["period"].lower()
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
        if re.search(r"(?:bonus|allowance|benefit|incentive|reimbursement|fee)\W*$", prefix):
            continue
        if re.match(r"\s*(?:in |as )?(?:bonus|incentive|reimbursement|performance.based|allowance)\b", suffix):
            continue
        if re.search(r"up\s*to\W*$", prefix):
            low = 0
        if high >= low:
            quotes.append((low, high, m.group().strip()))
    return quotes[0] if len(quotes) == 1 else None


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
    if not internship and re.search(r"\b(?:sde|swe|engineer)\s*[- ]?\s*(?:[2-9]|ii|iii|iv)\b", title):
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

    exp = re.findall(r"\b(\d+)(?:\s*[-–]\s*\d+)?\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:(?:relevant|professional|industry|work|prior|hands.on|software development)\s+){0,3}experience\b", body)
    if re.search(r"\b[1-9]\d*\+?\s*(?:years?|yrs?)\b", title) or any(int(n)*12 > prefs["professional_experience_months"] for n in exp):
        # A preferred qualification isn't necessarily a requirement.
        if re.search(r"(?:prefer|nice.to.have|bonus)", body) and not re.search(r"(?:minimum|at least|required)\s+(?:of\s+)?[1-9]", body):
            unknown.append("Check whether stated experience is mandatory")
        else:
            reject.append("Experience above profile requirement")
    elif not internship and not FRESHER.search(title + " " + body):
        unknown.append("Zero-experience eligibility unspecified")
    if re.search(r"\b(?:ph\.?d|doctoral|postdoctoral)\b", title):
        reject.append("Doctoral role")
    grad = re.search(r"\b20\d{2}\b", prefs.get("expected_graduation", ""))
    batches = re.findall(r"\b(?:class of|batch of|graduating in)\s+(20\d{2})\b", body)
    if grad and batches and grad.group() not in batches:
        unknown.append("Check graduation cohort: " + ", ".join(batches))

    if internship and re.search(r"\bunpaid\b", title + " " + re.sub(r"\bunpaid (?:leave|time off)\b", "", body)):
        reject.append("Advertised as unpaid")
    quotes = pay_bounds(post.compensation, internship) or pay_bounds(body, internship)
    if quotes:
        low, high, label = quotes
        threshold = (prefs["internship"]["minimum_monthly_inr"] if internship else prefs["full_time"]["annual_inr_must_exceed"])
        def qualifies(value):
            return value >= threshold if internship else value > threshold
        if not qualifies(high):
            reject.append("Below compensation cutoff: " + label)
        elif not qualifies(low):
            unknown.append("Pay range crosses cutoff: " + label)
        else:
            positives.append(("Indexed pay: " if post.review_note else "Advertised pay: ") + label)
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
