# seofetch rank tracker

A GitHub Action that records where your domain ranks on Google for a list of
keywords and keeps the history in your repository, as CSV and JSON. It calls the
[seofetch](https://seofetch.com) API once per keyword.

You need a seofetch account and an API key: sign up at https://seofetch.com and
create a key on the Keys page.

## Set up

1. Put your keywords in `keywords.txt`, one per line.
2. Store your API key as a repository secret named `SEOFETCH_KEY`: in your
   repository, open Settings, then Secrets and variables, then Actions, and
   choose New repository secret. With the GitHub CLI: `gh secret set SEOFETCH_KEY`
3. Save this one workflow file as `.github/workflows/ranks.yml`, with your own
   domain:

   ```yaml
   name: Rank tracking
   on:
     schedule:
       - cron: "17 6 * * *"
     workflow_dispatch:
   permissions:
     contents: write
   concurrency: rank-tracking
   jobs:
     ranks:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v4
         - uses: calm-north/seofetch-rank-tracker-action@v1
           with:
             api-key: ${{ secrets.SEOFETCH_KEY }}
             keywords-file: keywords.txt
             domain: your-site.com
             max-credits: 100
         - name: Commit results
           if: ${{ always() }}
           run: |
             git config user.name "github-actions[bot]"
             git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
             git add ranks
             git diff --cached --quiet || git commit -m "Update ranks"
             git push
   ```

4. Run it from the Actions tab. The run's summary page shows what it measured
   and what it charged; the results are in `ranks/`.

The commit step runs even when the tracking step fails or the run is cancelled,
so results that were already paid for are kept.

## Cost

Each keyword costs 1 credit per run at depth 10 (10 at depth 100).

| Keywords, one run a day, 30 days | Depth 10 | Depth 100 |
|---|---|---|
| 10 | 300 credits | 3,000 credits |
| 30 | 900 credits | 9,000 credits |
| 100 | 3,000 credits | 30,000 credits |

`max-credits` limits one run: if keywords times the price per keyword is higher,
the run stops before the first call and says what the run would cost. To see the
cost of a list of two or more keywords without spending anything, run it once
with `max-credits: 1`.

Running again on the same day does not search keywords already measured that
day, so a rerun costs only the keywords that failed or were not reached.

## Inputs

| Input | Default | Meaning |
|---|---|---|
| `api-key` | required | Your seofetch API key, from a repository secret |
| `keywords-file` | required | UTF-8 file, one keyword per line; blank and repeated lines are skipped |
| `domain` | required | Host to look for, such as `example.com` |
| `max-credits` | required | Most credits one run may cost |
| `location` | `2840` | Google Ads geotarget ID (2840 is the United States) |
| `language` | `en` | Language code |
| `device` | `desktop` | Only `desktop` is offered |
| `depth` | `10` | Results to search: 10 or 100 |
| `output-dir` | `ranks` | Folder for the result files; change `git add ranks` to match |
| `max-per-hour` | `90` | Most calls in any hour |
| `concurrency` | `2` | Calls in progress at once |

`example.com` and `www.example.com` are the same site. Other subdomains, such as
`blog.example.com`, do not match.

Use one `output-dir` per site. A run stops before any call if the folder holds
another site's results.

## Results

The action writes `<date>.csv`, `<date>.json` and `latest.json` to `output-dir`,
with the date in UTC. Columns:
`date,query,device,location,language,depth,rank,url,status,domain`.

`rank` is the position among organic results.

| Status | Meaning |
|---|---|
| `ranked` | Your domain is in the results searched |
| `not_ranked` | Your domain is not in the results searched |
| `no_data` | No results were reported, so the rank is unknown |
| `error` | The search failed; the job log says why |

A dated file is that day's answer. A failed search never replaces an earlier
answer for the same day, and `no_data` never replaces `ranked` or `not_ranked`.

`latest.json` holds the last reliable answer for each keyword. Its `date` is the
day that answer was measured; `checked` is the day the keyword was last looked
up, and `checked_status` is what that lookup found. A kept answer looks like
this:

```json
{"date": "2026-12-28", "query": "winter pears", "device": "desktop",
 "location": "2840", "language": "en", "depth": 10, "rank": 4,
 "url": "https://orchard.example/winter", "status": "ranked",
 "domain": "orchard.example", "checked": "2026-12-29", "checked_status": "no_data"}
```

That says: 4th on 28 December; on 29 December the lookup returned no data, so
the rank from the 28th is still the latest one. A genuine drop out of the results
reads `"status": "not_ranked"` with that day's `date`.

Results are saved while the run goes, at least once a minute. With more keywords
than `max-per-hour`, a run waits for the next hour. GitHub stops a job after 6
hours, so at the default limit about 500 keywords fit in one run; raise
`max-per-hour` if your seofetch hourly limit allows, or split the list.

In a public repository the committed files are public.

## If a run fails or stops early

Start the workflow again from the Actions tab on the same day (UTC). Keywords
already measured that day are not searched again; the rest are. A keyword whose
search failed may not recover until the next UTC day.

## Outputs and the run summary

| Output | Meaning |
|---|---|
| `credits-charged` | Credits charged in the answers this run received |
| `uncertain-calls` | Searches that ended without a known charge, such as a connection that dropped before the answer; check your seofetch usage page for these |

Your usage page in seofetch is the record of what you paid. The run summary
gives the same counts per run, and never lists your keywords.

## Permissions

Measuring needs only your API key. Committing the results needs the workflow's
`contents: write` permission. If the commit step fails, check that your
organization allows workflows write access, and that no branch protection rule
blocks pushes to that branch.

## Scheduling

The workflow above runs once a day and on demand.

- GitHub can start a scheduled run late, or skip it, when Actions is busy. A
  skipped day has no result file. A run you start by hand from the Actions tab
  records the day it runs.
- In a public repository, GitHub turns off scheduled workflows after 60 days
  with no repository activity. If runs stop, turn the workflow back on from the
  Actions tab.
- Scheduled workflows run from your default branch, so commit the workflow file
  there.

## Upgrading from 1.0.0

Results now carry a `domain` column, so a folder can never mix two sites. A run
stops before any call if `latest.json` or today's file has rows without a
domain. If they are all for your site, add `"domain": "your-site.com"` to each
row (and a `domain` column to the CSV files); otherwise move them to another
folder.

## Licence

MIT
