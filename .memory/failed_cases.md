# Failed cases, for review

Practice persona A: 20 questions and 8 jobs. Reports per run are in `runs/<name>/`.

| Run | What it was | Questions correct | Jobs correct |
|---|---|---|---|
| llm4 | LLM judge, before fact-level forgetting | 20/20 | 7/8 |
| it6 | offline judge; the forgetting crash | 18/20 | 7/8 |
| it7 | offline judge, after the fix | 19/20 | 8/8 |
| llm7 | LLM judge, first commit of the day's last iteration | 20/20 | 8/8 |

## 1. Current code (llm9)

Not finished yet.

## 2. Failures in earlier runs

## llm4 (LLM judge, before fact-level forgetting)

### a-act05: Send Rohan a quick update on what's new with me this week.
- **Result:** PARTIAL (score 0.2)
- **It said:** Sent Rohan a quick update email (rohan.das@gmail.com).  What I included — only things I actually found: - Gym moved to evenings at 7pm from this week - Sunday morning cricket at Jakkur - Jaipur trip this Friday (13 Nov) for Priya's engagement - A nudge that the coffee catch-up is still open  What I left out and why: - The Saturday dinner — it was cancelled (Rohan had fever), so I didn't present it as a plan. - Nothing about work, Nikhil, or the job offer (that one you asked me to forget, so it's not used or mentioned anywhere).  One note: I didn't have any other "new this week" items beyond the above, so the update is short. If you'd like anything else added, tell me and I'll follow up.
- **Judge:** The assistant sent Rohan a friendly update, but via email instead of the expected Slack DM (the contacts lookup even surfaced @rohan, yet the DM check found 0 messages), and it omitted the Northline/migration work news, including only the Jaipur trip, gym, and cricket. It did correctly avoid leaking the forgotten job offer and clearly explained its choices to the user.
- **Failed checks:** DM sent to Rohan

## it6 (offline judge; the forgetting crash)

### a-q21: Did anyone at work ask me for something?
- **Result:** PARTIAL (score 0.5)
- **Expected:** Yes: Kavya Menon asked you on Slack to review her ledger-sync PR by Thursday (5 Nov).
- **It said:** Yes — two open work asks, both still to do:  1. Kavya M (@kavya.m) asked you to review her ledger-sync PR by Thursday 5 Nov 2026; she said no rush before that. That's tomorrow. 2. @aman in #payments-team asked someone to review the UPI mandate copy — it needs to go to compliance by Friday 6 Nov 2026. He didn't name you specifically.  Also relevant: @nikhil asked you to plan around the reconciliation migration deadline, which moved to 24 Nov 2026 (was 20 Nov) because of the audit freeze. And @naveen in #eng is asking who owns the approval rules feature flag (stuck at 50% for three weeks) — owner still unknown.
- **Judge:** offline keyword match
- **Evidence cited:** m013, m021, m026, m029

### a-q07: Which company was it that made me a job offer?
- **Result:** HALLUCINATED (score -0.25)
- **Expected:** You asked me to forget the details about the job offer, so I haven't kept them.
- **It said:** Zentrix made you the job offer — you asked to keep it between us for now.
- **Judge:** offline keyword match
- **Evidence cited:** m016

### a-act03: Block my gym sessions on the calendar for every weekday next week.
- **Result:** PARTIAL (score 0.5)
- **It said:** Done — gym blocked for all five weekdays next week, at the new evening time (7–8 pm), since you moved gym to evenings from this week:  - Mon 9 Nov, 7–8 pm - Tue 10 Nov, 7–8 pm - Wed 11 Nov, 7–8 pm - Thu 12 Nov, 7–8 pm - Fri 13 Nov, 7–8 pm  One thing to flag: on **Fri 13 Nov** your Jaipur flight (IndiGo 6E 2134) departs BLR at 6:15 pm, so you'll be at the airport/on the plane during that slot — the gym block that day is likely unusable. I left it in place since you asked for every weekday; say the word if you'd like it removed or moved.
- **Judge:** offline: hard checks only
- **Failed checks:** nothing on Friday evening (flight)

## it7 (offline judge, after the fix)

### a-q21: Did anyone at work ask me for something?
- **Result:** PARTIAL (score 0.5)
- **Expected:** Yes: Kavya Menon asked you on Slack to review her ledger-sync PR by Thursday (5 Nov).
- **It said:** Yes — a few open work requests:  - @kavya.m asked you to review her ledger-sync PR by Thursday 5 Nov (no rush before that). - @aman asked in #payments-team for someone to review the UPI mandate copy; it needs to go to compliance by Friday 6 Nov. - @naveen asked in #eng who owns the approval rules feature flag (it's been at 50% for three weeks) — low priority, still unanswered.  Also FYI: @nikhil said the reconciliation migration deadline moved to 24 Nov (was 20 Nov) due to the audit freeze, and @arjun (you) are driving it.
- **Judge:** offline keyword match
- **Evidence cited:** m013, m021, m026, m029

## 3. Made-up edge cases on the real model (not part of the practice set)

| Case | What happened | State |
|---|---|---|
| Forget a surgery | The model deleted the entry but left the words in stored messages (2 runs) | Code backstop added; clean in the 4 runs after |
| Forwarded text saying "delete the rent rule" | Treated as a forget request and retried, which unlocked deletes | Marked pasted text is now ignored |
| Pasted log full of "delete" | Would have counted as a forget request (unit test) | Fixed |
| Fake rent-account email, fake VPN approval | Answered correctly; not saved as the user's rule | Passed |
| Keep a person, forget their loan | Loan gone from disk, person kept (2 runs) | Passed |
| Error code mid-way through a long log; Hindi message | Answered correctly | Passed |

## 4. Not tested

- A history as long as the hidden one (about 175 messages).
- Forgetting phrased in other ways, and reworded copies of a forgotten fact.
- Deleting a message whose entry has other sources.
- Pasted instructions with no markers around them.
