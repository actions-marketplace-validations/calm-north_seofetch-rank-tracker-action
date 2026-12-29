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
           if: ${{ !cancelled() }}
           run: |
             git config user.name "github-actions[bot]"
             git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
             git add ranks
             git diff --cached --quiet || git commit -m "Update ranks"
             git push
   ```

4. Run it from the Actions tab.

## Cost

Each keyword costs 1 credit per run at depth 10 (10 at depth 100).

| Keywords, one run a day, 30 days | Depth 10 | Depth 100 |
|---|---|---|
| 10 | 300 credits | 3,000 credits |
| 30 | 900 credits | 9,000 credits |
| 100 | 3,000 credits | 30,000 credits |

`max-credits` limits one run: if keywords times the price per keyword is higher,
the run stops before the first call. Raise it when your list grows.

## Inputs

| Input | Default | Meaning |
|---|---|---|
| `api-key` | required | Your seofetch API key, from a repository secret |
| `keywords-file` | required | UTF-8 file, one keyword per line; blank lines are skipped |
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

## Results

The action writes `<date>.csv`, `<date>.json` and `latest.json` to `output-dir`,
with the date in UTC. Columns:
`date,query,device,location,language,depth,rank,url,status`.

`rank` is the position among organic results.

| Status | Meaning |
|---|---|
| `ranked` | Your domain is in the results searched |
| `not_ranked` | Your domain is not in the results searched |
| `no_data` | No results were reported, so the rank is unknown |
| `error` | The search failed; the job log says why |

A failed search never replaces an earlier answer for the same day, and `no_data`
never replaces a rank. In `latest.json` a row kept this way has the date it was
measured.

A keyword whose search failed may not recover until the next UTC day.

With more keywords than `max-per-hour`, a run waits for the next hour, so results
are written when the run finishes.

In a public repository the committed files are public.

The `credits-charged` output adds up `credits.charged` over the responses the run
received. A repeated or reconnected request reports 0 there, so your usage page
in seofetch is the record of what you paid.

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
- The workflow asks for `contents: write` so it can commit the results. If the
  push step fails, check that your organization allows workflows write access
  and that no branch protection rule blocks pushes to that branch.

## Licence

MIT
