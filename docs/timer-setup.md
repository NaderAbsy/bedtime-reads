# Start the nightly build on time

GitHub's free timer often runs many hours late. A free outside timer (cron-job.org) can press the
"build now" button at 17:00 Amman time every day instead. It takes about ten minutes, once.

## 1. Make a GitHub key that can only do this one thing

1. On github.com: your profile picture (top right) → **Settings** → **Developer settings** (bottom of the
   left menu) → **Personal access tokens** → **Fine-grained tokens** → **Generate new token**.
2. Fill in:
   - **Token name:** `bedtime-reads timer`
   - **Expiration:** the longest you're comfortable with, up to a year. Put a reminder in your calendar
     for a week before: the timer stops working when the key expires.
   - **Repository access:** **Only select repositories** → `bedtime-reads`
   - **Permissions** → repository permissions → **Actions** → **Read and write**. Nothing else.
     (GitHub adds *Metadata: read-only* by itself.)
3. **Generate token**, and copy it. GitHub shows it only once.

Treat the key like a password: paste it only into cron-job.org in step 2. Never put it in this repository
(it's public), in a chat or in an email. With these settings it can start, stop and manage this project's
builds; it can't change files or touch your other projects.

## 2. Set up the timer

1. Create a free account at https://cron-job.org and make a new cron job.
2. Fill in (the labels on the site may differ slightly):

| Setting | Value |
|---|---|
| Title | `Bedtime Reads` |
| URL | `https://api.github.com/repos/NaderAbsy/bedtime-reads/actions/workflows/daily.yml/dispatches` |
| Schedule | Every day at 17:00 |
| Time zone | Asia/Amman. If you can't choose one, check which the site uses; 17:00 in Amman is 14:00 UTC. |
| Request method | `POST` |
| Request body | `{"ref":"main"}` |
| Notify on failure | On |

3. Add these headers:

| Header | Value |
|---|---|
| `Authorization` | `Bearer ` followed by your key (keep the space after Bearer) |
| `Accept` | `application/vnd.github+json` |
| `Content-Type` | `application/json` |

## 3. Check it

Use the site's test run. A 200 or 204 answer means it worked, and a new *Build tonight's page* run appears within
seconds at https://github.com/NaderAbsy/bedtime-reads/actions.

| Answer | Meaning |
|---|---|
| 401 | The key is wrong, expired, or missing the word `Bearer` |
| 403 | The key lacks **Actions: Read and write** |
| 404 | The address has a typo, or the key wasn't given access to `bedtime-reads` |
| 422 | The request body isn't exactly `{"ref":"main"}` |

To stop the timer at any time, disable the job on cron-job.org or delete the key on GitHub.
