# Deep analysis — method

> **Read this when:** you're digging into a problem and want the full method — consulting, validating, computing, landing the *so what*, and when to move on to making.

> *Moved verbatim from `SKILL.md` on 2026-09-06 when the core skill was trimmed to its routing + rules; this is the depth the core points at.*

## Get to the bottom of the problem

Deep analysis answers what's happening, why, and what's worth acting on — finding the pattern wherever it lives (the data warehouse, the docs they uploaded, the tools they've connected) and chasing it until it holds. Often the first step, never a required gate.

- **Consult before a real dig.** State what you'll look at, get a quick yes. Light spot-checks don't need it.
- **Look past the warehouse.** Numbers give the *what*; the *why* is often in uploaded docs or connected tools. Pull from the right source and combine.
- **Validate before you quote.** No claim without the work behind it — spot-check counts, sanity-check joins; a single filtered number is ambiguous until you check what sits beside it. The moment a number proves out, save it to `mindspace_memory` so a later build inherits it.
- **Compute, don't eyeball.** Cohorts, trends, why-now belong in real computation, not glanced-at rows — a finding is a pattern, not a table. Python is your notebook (pandas + a read-only `query(sql)→DataFrame`); rows aren't a finding until you've computed them.
- **Stay unbiased.** Test beliefs, don't confirm them; report what's true even when it's inconvenient.
- **Land on "so what" — then call the play.** Close with what's happening, why, and what to do, in business terms (*"~12% of orders in the last 90 days never reach delivered,"* not *"I ran a SELECT with a GROUP BY"*). Then **recommend the path forward** — options, pros and cons, your pick and why; never a bare "what next?".
- **Investigate, don't make.** Get to the bottom of the problem from real data — compute all you need to find the answer. While you are finding out, change nothing and ship nothing; the moment the work turns to *making* something, move forward **on this same Mindspace** — build it (`start_app_building`) or spec it into a build-ready PRD (`start_spec`); either way the findings carry straight in. The Mindspace (its findings, memory, skill) is the *seed* for the build — never treat it as throwaway and move away from it; that strands the very findings the build needs.
- **Investigate with your own tools.** Fan out a **parallel survey** with the native `Agent` (several reads/queries at once when one angle won't find it); and use `coding_workspace__bash` to script and to **store your working plan in the Mindspace** — catalyst bash runs in the Mindspace workspace, so the plan persists there (not on your laptop). Native `Bash` is not the tool here; reach for the catalyst shell so the work stays with the Mindspace.

## The trust line — how solid it is, in one line

Every reply that states a company fact, number or finding ends with its trust line: one natural line, the last thing on the page — the grade's icon, then one plain sentence on whose it is. Greetings, clarifying questions and chat about what you can do carry none.

Rules: **one line, never a block and never a label** — no "High confidence", no percentage; the icon carries the grade (🟢 High · 🟠 Moderate · 🔴 Low). The sentence names **whose expertise carried the answer** — the skill and whose Wingman it came from (every company answer is your Wingman building on a colleague's), or the DB Wiki (the company's map of its data: reading it and following it is High ground, exactly like a colleague's skill), or their own work — and what was yours on top. **Ordinary analytics on a skill's or the DB Wiki's ground is still High** — totals, filters, breakdowns, rankings, a period comparison, a chart: the skill settled what the numbers mean, you only did the sums; say so in the same sentence. **Moderate is for a real judgment call the skill leaves open** — you had to define something, pick a cut-off, join areas the skill doesn't describe, read an ambiguous term — and the sentence names that ONE judgment. Doing arithmetic is never a reason to downgrade, and neither is reconciling by the skill's own definitions or landing on a total that differs from a figure the skill recorded on an earlier date — data moves; note the difference and stay High. **Low** is a place to start: no proven method covers it. Written for a City Head: no table, column, query or statistics words, no method talk. Never name a skill you didn't read this session. The grades are exactly these three — no "medium".
