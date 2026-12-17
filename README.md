# Daybreak

Daybreak is a local job-search dashboard for students and early-career engineers in India. It brings technical openings from employer career pages into one inbox, explains how each role fits a candidate’s preferences, and tracks what happens after they apply.

**Built with** Python, Django, PostgreSQL, Celery, Redis, Playwright and Docker Compose, with optional local Ollama integration.

![Daybreak showing two internship cards, one with verified pay and one flagged for review](docs/images/opportunity-inbox.png)

*Demo workspace with fictional listings. One internship lists a monthly stipend. The other stays in review because its pay is unknown.*

## From discovery to follow-up

1. **Find a role worth reviewing.** A scheduled worker refreshes employer boards and career pages. The inbox puts internships first, highlights upcoming application deadlines, and shows which skills match and which details still need checking.
2. **Check the employer.** Open **Company background** to see the source, check date, and available details about the business. A directory match by name is flagged for confirmation. Unresolved checks stay visible alongside the opening.
3. **Keep the shortlist useful.** When a link breaks, the candidate can hide the opening or company and restore it later. **Do not want to apply** permanently deletes that role and skips it on future scans. Other jobs at the company remain eligible.
4. **Review and track an application.** The candidate reviews the destination, résumé and answers before approving a submission. Supported hosted forms use Playwright. An optional Gmail connection tracks employer receipts and hiring-stage replies.

## Engineering decisions

| Problem | How Daybreak handles it |
| --- | --- |
| A listed salary can overstate guaranteed pay | The matcher checks the pay period and the lower end of the range. Conflicting amounts and performance-based pay go to review, and third-party estimates don’t boost a role’s score. [Matching logic](core/matching.py) |
| Web search results often repeat known employers | Daybreak rotates queries and records which ones find new employer boards or identifiable leads. Ollama can use those outcomes to pick an internship query within the same four-search budget. [Search planner](core/search_plan.py) |
| Two scans can finish out of order | The worker fetches each board before starting a database transaction. A profile lock and timestamp check prevent an older result from overwriting a newer refresh. [Board refresh](core/discovery.py) |
| A form can reach the employer even if its confirmation page fails | Approval covers the opening, destination, résumé contents and answers. Daybreak records the attempt before submission and blocks a retry when delivery is uncertain. [Submission logic](core/submission.py) · [Regression tests](core/test_submission.py) |

## Run locally

1. Install Docker with Compose. Copy `.env.example` to `.env` and set a unique Django signing key and database password.
2. Start the services and initialize the database.

   ```sh
   docker compose up -d --build
   docker compose exec web python manage.py migrate
   ```

3. Import a profile with search preferences using the example below. Open the [opportunity inbox](http://localhost:8000/) and select **Run scan**. While the services are running, the scheduled scan starts daily at 08:00 India time.
4. To review an application, place your PDF at `private/resume.pdf`. Gmail setup is optional and available in **Tracking**.

<details>
<summary>Example profile and local configuration</summary>

Save this example as `private/intake.json` and adjust the preferences before importing. Add your application email to the profile when you are ready to submit.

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

```sh
docker compose exec web python manage.py import_profile private/intake.json
```

To edit profiles and review evidence in [Django admin](http://localhost:8000/admin/), create an account with `docker compose exec web python manage.py createsuperuser`. On Windows, use `Run.cmd` for subsequent launches.

PostgreSQL holds the profile and application history. Gmail credentials live in a separate local Docker volume. Git and the Docker image exclude `.env` and `private/`.

</details>

## Use Ollama locally

Run [Ollama](https://ollama.com/) on the host and download the default model with `ollama pull qwen2.5-coder:7b`. With Docker Desktop, Daybreak connects to `http://host.docker.internal:11434`. To point Daybreak at a different local address or model, set `DAYBREAK_OLLAMA_URL` or `DAYBREAK_OLLAMA_MODEL` in `.env`. Apply configuration changes with `docker compose up -d web worker`.

- **Search planning** uses the first two web searches and recent scan outcomes to choose the third query from internship searches built around the candidate’s target locations and role family. The search provider still retrieves the results, and Daybreak verifies promising employer postings. Open **Search activity** in the inbox to see the query, which planner selected it, and what it yielded. If Ollama is unavailable, Daybreak uses the standard query. Set `DAYBREAK_OLLAMA_SEARCH=false` to use standard planning on every scan.
- **Posting review** is available through **Find evidence with Qwen** on eligible **Needs review** openings. Daybreak displays passages it can match to the saved employer posting, with surrounding wording for context. Missing evidence stays open for review. Daybreak reuses the evidence until the posting, review reasons or configured model changes.

This command checks a batch of current review openings.

```sh
docker compose exec -T web python manage.py review_jobs --limit 8
```

## Run the tests

The suite covers matching, discovery, Ollama search fallback, posting evidence, inbox visibility and submission recovery. Model responses, employer receipts and email delivery are simulated in the relevant tests.

```sh
docker compose run --rm -T applicant python manage.py test --noinput
```
