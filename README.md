# my_skills

A Claude Code plugin with my own skills.

| Skill | What it does |
|---|---|
| [token-usage-report](plugins/my-skills/skills/token-usage-report/) | Makes an HTML report of your Claude Code token usage, with what the same use would cost at API prices |

## Install

In Claude Code:

```
/plugin install my-skills --marketplace kenny-wong/my_skills
```

On versions before 2.1.275, do it in two steps in a terminal:

```bash
claude plugin marketplace add kenny-wong/my_skills
claude plugin install my-skills@my-skills
```

Start a new session afterwards. To get a newer version later, run `claude plugin marketplace update my-skills` and then `claude plugin update my-skills@my-skills`.

## token-usage-report

Run it with `/my-skills:token-usage-report`, or ask "how many tokens have I used this month?".

The report is one HTML file that works offline. It shows:

- tokens for each subscription period, with and without cache reads
- charts of total tokens, output tokens and API price, by day (by week for long ranges)
- breakdowns by token type, project and model
- what the same use would cost at API prices, beside what the plan cost
- a switch between currencies (GBP, HKD and USD unless you choose others)

Ask for usage month by month to get a second page instead: a tab for each month, and an All tab that compares the months.

It counts from the transcripts on your computer. Those are deleted after 30 days by default, so the skill keeps its own record of the counts. Run it at least that often to keep a full history.

**Needs:** Python 3.11 or later. Chrome is used only for the screenshot check.

**Set up:** the first time, the skill asks for your subscription periods. You can also copy `assets/config.example.json` to `~/.claude/token-usage-report/config.json` and fill it in yourself. To give projects nicer names, copy `assets/projects.example.json` to `projects.json` in the same folder. Names follow the folder each response ran in, so a session that moves between repos is split between them.

**Good to know**

- Everything stays on your computer. The only thing the script downloads is the European Central Bank's exchange rates.
- Your records, project names and payments are kept in `~/.claude/token-usage-report/`. Updating or removing the plugin leaves that folder alone, so delete it yourself if you no longer want it.
- API and plan prices are in `assets/prices.json`, with the date they were checked. The skill checks them again when they get old. The local plan prices are UK ones, with 20% VAT.
- The API price is an estimate, not a bill. claude.ai chats, cloud sessions and other computers are not counted.

This is a personal project, not an official Anthropic one.

## Licence

[MIT](LICENSE)
