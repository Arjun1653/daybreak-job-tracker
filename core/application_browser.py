"""Applicant-facing hosted ATS forms. Only the approved submit path sends data."""
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from django.db import connections
from .submission import SubmissionError

SUBMIT = re.compile(r"^(?:submit (?:my |your |an? )?application|submit)$", re.I)
RECEIPT = re.compile(
    r"^(?:(?:thank you|thanks) for (?:your application|applying)(?:[!.]| to .{1,100})?"
    r"|(?:your )?application (?:has been |was )?(?:successfully )?(?:submitted|received)[!.]?"
    r"|we(?: have|'ve|’ve) received your application[!.]?)$", re.I)
ALIASES = {
    "full name": "name", "legal name": "name", "email address": "email",
    "phone number": "phone", "mobile number": "phone", "current location": "location", "location (city)": "location",
    "linkedin profile": "linkedin", "linkedin url": "linkedin", "linkedin profile url": "linkedin",
    "github url": "github", "github profile": "github", "portfolio url": "portfolio",
}


def normalized(value):
    return " ".join(unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
                    .lower().strip(" *:\n\t").split())


def question_label(meta):
    label = meta["label"] or meta["id"] or meta["name"] or "Unlabelled question"
    return " ".join(label.split()).rstrip(" *✱")


FIELD = """el => {
    const label = [...(el.labels || [])].map(l => l.innerText).join(' ').trim()
        || el.getAttribute('aria-label')
        || (el.getAttribute('aria-labelledby') || '').split(/\\s+/).map(id=>document.getElementById(id)?.innerText || '').join(' ').trim()
        || el.closest('.application-question')?.querySelector('.application-label')?.innerText
        || el.name || el.id || el.placeholder;
    return {label, name:el.name, id:el.id, type:el.type, required:el.required ||
        el.getAttribute('aria-required')==='true' || /[*✱]/.test(label),
        tag:el.tagName, editable:!el.disabled && !el.readOnly};
}"""


def fill_form(scope, fields, upload, answers):
    missing = []
    used_resume = False
    for control in scope.locator("input,select,textarea").all():
        meta = control.evaluate(FIELD)
        kind = meta["type"]
        if not meta["editable"] or kind in ("hidden", "button", "submit", "reset"):
            continue
        if kind != "file" and not control.is_visible():
            continue
        label = question_label(meta)
        key = normalized(label)
        if kind == "file":
            if any(re.fullmatch(r"(?:attach |upload |attach your |upload your )?(?:resume|cv)(?:/cv)?",
                                normalized(s or "")) for s in (label, meta["id"], meta["name"])):
                control.set_input_files(upload)
                used_resume = True
            elif meta["required"]:
                missing.append(label)
            continue
        value = answers.get(label)
        if value is None:
            value = fields.get(ALIASES.get(key, key))
        if kind in ("checkbox", "radio"):
            # Only an explicit answer may change a choice or consent.
            if label in answers and answers[label] in ("Yes", "No"):
                if answers[label] == "Yes":
                    control.check()
                elif kind == "checkbox":
                    control.uncheck()
        elif value and control.get_attribute("role") == "combobox":
            control.fill(value)
            option = scope.page.get_by_role("option", name=value, exact=True)
            try:
                option.first.wait_for(state="visible", timeout=3000)
            except Exception as exc:
                raise SubmissionError(f"Select a listed option for {label}.") from exc
            if option.count() != 1:
                raise SubmissionError(f"Ambiguous selection for {label}.")
            option.click()
        elif value and kind in ("text", "email", "tel", "url", "textarea", "search", "number"):
            control.fill(value)
        elif value and kind == "select-one":
            control.select_option(label=value)
        elif meta["required"] and not control.input_value():
            missing.append(label)
    if missing:
        raise SubmissionError("The form needs answers for: " + ", ".join(dict.fromkeys(missing)))
    if not used_resume:
        raise SubmissionError("Could not identify the résumé upload on this form.")


def open_form(page, job, target):
    provider = job.board.split(":", 1)[0]
    suffix = {"lever": "/apply", "ashby": "/application", "greenhouse": ""}[provider]
    response = page.goto(target + suffix, wait_until="domcontentloaded", timeout=35000)
    if response is None or not response.ok:
        raise SubmissionError("The employer application page is unavailable.")
    submit = page.get_by_role("button", name=SUBMIT)
    submit.first.wait_for(state="visible", timeout=15000)
    verify_opening(page, target, suffix)
    if not page.get_by_role("heading", name=job.title, exact=True).count():
        raise SubmissionError("The employer’s displayed role title differs from the approved title.")
    if submit.count() != 1:
        raise SubmissionError("The form has an ambiguous submit button.")
    form = submit.locator("xpath=ancestor::form[1]")
    if provider == "ashby" and not form.count():
        form = page.locator(".ashby-job-posting-right-pane").filter(has=submit)
    if form.count() != 1:
        raise SubmissionError("The employer uses an unsupported application form.")
    action = form.evaluate("f => new URL(f.action || location.href, location.href).origin")
    if action != "https://" + urlsplit(target).netloc:
        raise SubmissionError("The form submits to a different origin.")
    return form, submit, suffix


def verify_opening(page, target, suffix):
    clean = urlsplit(page.url)._replace(query="", fragment="").geturl().rstrip("/")
    if clean not in {target, target + suffix}:
        raise SubmissionError("The application redirected away from the approved opening.")


def submit_on_page(page, job, target, fields, upload, answers, before_click):
    form, submit, suffix = open_form(page, job, target)
    receipt = page.get_by_text(RECEIPT)
    if receipt.count() and receipt.first.is_visible():
        raise SubmissionError("The page already displays a submission confirmation.")
    fill_form(form, fields, upload, answers)
    invalid = form.locator("input:invalid,select:invalid,textarea:invalid").all()
    if invalid:
        labels = [c.evaluate(FIELD)["label"] or "Unlabelled field" for c in invalid]
        raise SubmissionError("Check these form answers: " + ", ".join(dict.fromkeys(labels)))
    verify_opening(page, target, suffix)
    destination = submit.evaluate("b => new URL(b.getAttribute('formaction') || b.form?.action || location.href, location.href).origin")
    if destination != "https://" + urlsplit(target).netloc:
        raise SubmissionError("The submit button points to a different origin.")
    submit.click(trial=True, timeout=5000)
    # Playwright runs an event loop on this thread. Commit the Django claim on
    # a separate connection and wait for it before issuing the irreversible click.
    def claim():
        try:
            before_click()
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(claim).result()
    submit.click(timeout=10000)
    receipt.first.wait_for(state="visible", timeout=15000)
    current = urlsplit(page.url)
    if current.scheme != "https" or current.netloc != urlsplit(target).netloc:
        raise SubmissionError("Confirmation came from an unexpected site.")
    return receipt.first.inner_text().strip() + " | " + current._replace(query="", fragment="").geturl()


def browser_action(action, *args):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page(accept_downloads=False)
            page.set_default_timeout(8000)
            return action(page, *args)
        finally:
            browser.close()


def inspect_on_page(page, job, target):
    form, _, _ = open_form(page, job, target)
    result = []
    for control in form.locator("input,select,textarea").all():
        info = control.evaluate(FIELD)
        if info["editable"] and (control.is_visible() or info["type"] == "file"):
            result.append(("Required: " if info["required"] else "Field: ") + question_label(info))
    return result


def inspect_application(job, target):
    return browser_action(inspect_on_page, job, target)


def submit_application(job, target, fields, upload, answers, before_click):
    return browser_action(submit_on_page, job, target, fields, upload, answers, before_click)
