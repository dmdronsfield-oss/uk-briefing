# UK Briefing

A phone-friendly page of the main UK news stories, rebuilt automatically about every 30 minutes.

`build.py` reads the public RSS feeds of several UK outlets, groups articles about the same story, and ranks stories by how many outlets are covering them and how prominently. The GitHub Actions workflow in `.github/workflows/update.yml` runs it on a schedule and publishes the result to GitHub Pages, so nothing needs to run on your own computer.

To change the outlets, the number of stories or the schedule, edit the settings at the top of `build.py` or the `cron` line in the workflow.

Run it locally with `python3 build.py`, then open `site/index.html`.
