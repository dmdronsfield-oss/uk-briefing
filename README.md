# UK Briefing

A phone-friendly page of the main UK news stories, rebuilt automatically about every 30 minutes.

`build.py` reads the public RSS feeds of several UK outlets, groups articles about the same story, files each story under a section (UK, Politics, World, Business, Science, Culture, Sport) and ranks stories by how many outlets are covering them and how prominently. The GitHub Actions workflow in `.github/workflows/update.yml` runs it on a schedule and publishes the result to GitHub Pages, so nothing needs to run on your own computer.

On the page:

- **New since you last looked** lists stories that were not on the page at your previous visit. This is remembered in the browser on each device, not on a server.
- **Sport** is off by default. Turn it on with the switch at the bottom of the page.

To change the outlets, the number of stories or how strictly articles are grouped, edit the settings at the top of `build.py`. To change the schedule, edit the `cron` line in the workflow.

Run it locally with `python3 build.py`, then open `site/index.html`.
