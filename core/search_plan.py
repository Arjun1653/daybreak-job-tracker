"""Plan a small, varied set of searches using only public role vocabulary."""
import re
from collections import Counter

from .models import DiscoveryRun


SPECIALTIES = {
    "backend": ("django", "fastapi", "postgresql", "redis", "python"),
    "machine learning": ("pytorch", "machine learning", "deep learning", "computer vision"),
    "full stack": ("react", "typescript", "javascript", "django"),
    "mobile developer": ("dart", "flutter", "android"),
    "devops": ("docker", "aws", "kubernetes"),
}
SITES = ("jobs.lever.co", "jobs.ashbyhq.com", "job-boards.greenhouse.io")


def query_plan(profiles):
    history = list(DiscoveryRun.objects.filter(state__in=["complete", "partial"]).exclude(
        search_stats={}).order_by("-pk").values_list("search_stats", flat=True)[:12])
    uses, value = Counter(), Counter()
    for run in history:
        for entry in run.get("queries", []):
            family = entry["family"]
            uses[family] += 1
            value[family] += 4 * entry["boards"] + min(entry["leads"], 2)

    skills = set()
    cities = []
    remote = False
    for profile in profiles:
        prefs = profile.search_preferences
        skills.update(s.casefold() for s in profile.evidence.filter(category="skill").values_list("subject", flat=True))
        for city in prefs["onsite_or_hybrid_cities_ranked"]:
            if city not in cities and re.fullmatch(r"[\w .-]{2,45}", city):
                cities.append(city)
        remote |= prefs["remote_from_india"]
    if remote:
        cities.append("remote India")
    if not cities:
        cities.append("India")
    focus = [name for name, terms in SPECIALTIES.items() if any(
        skill.startswith(term) for skill in skills for term in terms)]
    focus = focus or ["backend", "full stack"]
    # Reward new verified boards over snippets. Explore the least tried specialty too.
    best = max(focus, key=lambda name: (value[name] + 1) / (uses[name] + 1))
    alternatives = [name for name in focus if name != best] or ["software developer"]
    explore = min(alternatives, key=lambda name: uses[name])
    turn = DiscoveryRun.objects.exclude(search_stats={}).count()
    def location(offset):
        city = cities[(turn + offset) % len(cities)]
        return city if "india" in city.casefold() else city + " India"

    board = SITES[turn % len(SITES)]
    broad = ("software engineer intern", "SDE intern", "software engineering internship")[(turn // len(SITES)) % 3]
    return [
        (best, f'"{best} intern" stipend "per month" {location(0)}'),
        ("hosted", f'site:{board} "{broad}" India'),
        (explore, f'"{explore} intern" stipend {location(1)} careers'),
        ("graduate", f'"new grad" software engineer {location(2)} "LPA" careers'),
    ]
