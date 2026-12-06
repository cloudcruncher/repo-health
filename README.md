# repo-health

Daily check of every public, non-archived repo owned by this account:

- **Scheduled workflows**: enabled, last scheduled/manual run not failed, and a success within the cron's interval + 12h grace.
- **GitHub Pages**: the site returns HTTP 200.
- **Automated issues**: open issues created by `github-actions[bot]` (e.g. "new source editions" watchers) — the workflow is green but the data needs a hand.

Problems go in one issue labelled `repo-health`. It is opened when something breaks, gets a comment (and so an email) when the set of problems changes, and is closed when everything passes. The full table is in each run's job summary.

New repos are picked up automatically. Standard library Python only.

```sh
python3 -m unittest                                       # tests
GH_TOKEN=$(gh auth token) python3 repo_health.py <owner>  # run locally
```
