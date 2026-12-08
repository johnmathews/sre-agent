# Weekly SRE email: layout

- **Status:** question 1 decided (layout A); question 2 decided (log errors: C, top 5 with a week strip and a status column; rules as proposed)
- **Link:** https://claude.ai/artifact/BMgQoeViRawgmpFJ24Ae5P
- **Question:** how should the weekly report email be laid out so John reads it?

## Brief

John (2026-12-08): "It's too verbose and I never read it." Keep: what needs him, log errors by service,
backups + storage, Claude cost. "It needs to be scannable - bullet points and lists. Use color coding - red is
bad and green is bau or nominal. Use basic formatting similar to markdown - headings and emphasis. Use emoji
very sparingly. A graphic or figure might be a quicker way to see a problem in some situations." Plus a new
site-traffic section (JOH-28).

## Options

- **A. Status board, then detail (recommended, chosen).** Five coloured lines (needs you, log errors, backups,
  Claude cost, site traffic), then a numbered "Needs you" list and short sections with grey HTML bars.
- **B. Sections only.** A red "needs you" box, then a verdict line and up to three bullets per area.

## Decisions

1. Layout: A (John: "A. Status board").
2. Claude cost covers every app through the LLM gateway plus the SRE agent's own, per app (John: "All apps").
3. Red = act on it, green = normal; traffic changes stay grey; bars grey.
5. Log errors (round 2): top 5 by count, each with a 7-day strip and a status column (still happening red or grey, stopped green); stopped = no error in the last 24 h; red = still happening and new, up more than 50% or constant; only red can become a needs-you item (John: "C. Top 5 + status", rules "As proposed").
4. Send time stays Tuesday 20:00 CET; image updates are one line in the footer.

## Rounds

- 2026-12-08 round 2: John: "the most important thing for me to know is if an issue is ongoing or if its resolved". Three options for the log-errors section from real Loki counts (6-hour blocks): A grouped by status with a week strip (recommended), B grouped, words only, C top 5 with a status column. John chose C and the proposed rules.

- 2026-12-08: two options published; A chosen.
