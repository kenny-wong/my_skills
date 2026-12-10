# my_skills

Skills for Claude Code. Each folder is one skill.

| Skill | What it does |
|---|---|
| [token-usage-report](token-usage-report/) | Makes an HTML report of your Claude Code token usage, with what the same use would cost at API prices |

## Install

Copy a skill's folder into `~/.claude/skills/`, then start a new session:

```bash
git clone https://github.com/kenny-wong/my_skills.git
cp -r my_skills/token-usage-report ~/.claude/skills/
```

## token-usage-report

Run it with `/token-usage-report`, or ask "how many tokens have I used this month?".

The report is one HTML file that works offline. It shows:

- tokens for each subscription period, with and without cache reads
- charts of total tokens, output tokens and API price, by day (by week for long ranges)
- breakdowns by token type, project and model
- what the same use would cost at API prices, beside what the plan cost
- a switch between currencies (GBP, HKD and USD unless you choose others)

It counts from the transcripts on your computer. Those are deleted after 30 days by default, so the skill keeps its own record of the counts. Run it at least that often to keep a full history.

**Needs:** Python 3.11 or later. Chrome is used only for the screenshot check.

**Set up:** copy `assets/config.example.json` to `state/config.json` and fill in your subscription periods, or let the skill do it with you. To give projects nicer names, copy `assets/projects.example.json` to `state/projects.json`.

You can also run the script yourself:

```bash
cd ~/.claude/skills/token-usage-report
python scripts/report.py scan     # count new transcripts and show what is on record
python scripts/report.py build    # write the report to your Documents folder
```

**Good to know**

- Everything stays on your computer. The only thing the script downloads is the European Central Bank's exchange rates.
- `state/` holds your project names and payments. It is ignored by git: keep it that way.
- API and plan prices are in `assets/prices.json`, with the date they were checked. The skill checks them again when they get old. The local plan prices are UK ones, with 20% VAT.
- The API price is an estimate, not a bill. claude.ai chats, cloud sessions and other computers are not counted.

This is a personal project, not an official Anthropic one.
