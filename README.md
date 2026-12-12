# Daybreak

Daybreak is a local workspace for finding technical internships and entry-level jobs. The openings inbox shows employer listings alongside pay, location, experience requirements and the reasons a role matched. The application tracker keeps submissions, employer replies and follow-ups together.

## Run locally

1. Install Docker with Compose. Copy `.env.example` to `.env` and replace the example signing key and database password with strong, unique values.
2. Run `docker compose up -d --build`, then `docker compose exec web python manage.py migrate`.
3. Create a local administrator with `docker compose exec web python manage.py createsuperuser`. Open [Django admin](http://localhost:8000/admin/) to manage your profile, search preferences and reviewed evidence.
4. Place your application PDF at `private/resume.pdf`. Open the [opportunity inbox](http://localhost:8000/) and select **Run scan**. On Windows, subsequent launches can use `Run.cmd`.

To import a local intake file, run `docker compose exec web python manage.py import_profile private/intake.json`. The file has a `profile` object and an `evidence` array. The profile's `search_preferences` controls location, experience, graduation and pay matching. For example, a search for internships in Pune or remote from India can use the following intake file. Adjust the values before importing.

```json
{
  "profile": {
    "full_name": "Example Candidate",
    "search_preferences": {
      "onsite_or_hybrid_cities_ranked": ["Pune"],
      "remote_from_india": true,
      "professional_experience_months": 0,
      "internship": {"minimum_monthly_inr": 25000, "preferred_end_month": "2028-06"},
      "full_time": {"annual_inr_must_exceed": 800000, "annual_inr_prefer_above": 1000000}
    }
  },
  "evidence": []
}
```

## Discovery and applications

While the services are running, the worker checks employer boards and career pages daily at 08:00 India time. The inbox prioritizes internships and flags listings that need a closer look. **Tracking** shows application activity and offers an optional Gmail connection for approved email applications and employer replies.

Review the opening, résumé and answers before approving a submission. Hosted Lever, Greenhouse and Ashby forms support browser submission. Custom forms can require manual completion. Check the employer receipt before retrying an uncertain submission.

## Local data

The profile, evidence, watchlist and application history live in PostgreSQL. Gmail credentials live in a separate Docker volume. Keep your résumé, intake and per-opening answers under `private/`. Both this directory and `.env` are excluded from Git and the Docker image.

## Tests

With the local database running, use `docker compose run --rm -T applicant python manage.py test --noinput`. The submission tests use fixtures and simulated deliveries.
