# Testing the web app by hand, with a keyboard and a screen reader

**Status: not done yet.** Automatic checks find missing labels and weak colours. They cannot tell whether a person understands what is read aloud. Only this test can.

**Time:** at most 15 minutes, after the preparation. If the time is up, stop and note how far you came.

**You need:** Firefox, and Orca, a free screen reader that is part of Ubuntu. On Windows use the free NVDA. The words can differ a little: "button" may come before or after the name, for example. What counts is whether you know what to do.

## Preparation (not part of the 15 minutes)

1. Start the app with the fake model and add the sample cases, as in the [README](../../README.md#web-app), including the published policy "Return window". The case "Returning an unused jacket" must have no draft yet.
2. Open <http://localhost:8000> in Firefox. Sign out if you are signed in.
3. **Put the mouse away.** Turn Orca on with `Alt` + `Super` + `S`. The same keys turn it off. `Super` is the Windows key. If nothing is read, turn up the sound, or start `orca` in a terminal.

| Key | Does |
|---|---|
| `Tab`, `Shift` + `Tab` | Next, or previous, link, button or field |
| `Enter`, `Space` | Press a link or button; `Space` also ticks a box |
| `H`, `Shift` + `H` | Next, or previous, heading |
| `Down`, `Up` | Read the next, or previous, line |
| `Insert` + `A` | Change between reading and typing, if letters jump instead of being typed |
| `Ctrl` | Be quiet |

At every step, two things must be true. **You always see where you are:** a clear frame around the link, button or field. **You never get stuck:** `Tab` always goes on.

## The test

Write "yes" or what went wrong into the last column.

### A. Signing in (2 minutes)

| # | Do | You should hear or see | OK? |
|---|---|---|---|
| 1 | Reload the page with `F5` | "Email", and that it is a field to type in. The frame is there | |
| 2 | Press `Enter` without typing | "Enter your email". The frame is still in "Email" | |
| 3 | Type `sample-agent@example.com`, `Tab`, a wrong password, `Enter` | "The email or password is not right". It does not say which one. Your password is never read aloud | |
| 4 | Type the right password, `Enter` | "Cases", as a heading | |

### B. Finding the case (2 minutes)

| # | Do | You should hear or see | OK? |
|---|---|---|---|
| 5 | Press `Tab` a few times | "Mine", "Unassigned in my teams", "All", then "Status" with "Any". You can tell which list you are in | |
| 6 | Press `Tab` until you hear "Returning an unused jacket", then `Enter` | The number of the case and its subject, as a heading | |
| 7 | Press `H` several times | "Change the status", "Description", "Messages and notes", "Write", "AI draft". You could find each part again | |

### C. Writing a note (2 minutes)

| # | Do | You should hear or see | OK? |
|---|---|---|---|
| 8 | Press `Tab` until you hear "Internal note" | That it is chosen, out of two. It must be clear that the other one is "Reply to customer" | |
| 9 | `Tab`, type `Test by hand`, `Tab` | "Your note for colleagues", with "Only staff can read this, never the customer". Then the button "Save for colleagues" | |
| 10 | Press `Enter` | "Saved for colleagues", without searching for it | |

### D. The AI draft (3 minutes)

| # | Do | You should hear or see | OK? |
|---|---|---|---|
| 11 | Press `Tab` until "Ask for a draft", then `Enter`. Wait and press nothing | "Working on it. This can take up to 3 minutes". After about 10 seconds "The draft is ready". Both by themselves | |
| 12 | Press `H` several times, then `Down` | "Summary (only for staff)", "Category and priority", "Reply", "Sources". You can tell what the AI wrote, and which sentence has a source | |

### E. Changing and sending the reply (4 minutes)

| # | Do | You should hear or see | OK? |
|---|---|---|---|
| 13 | Press `Tab` until "Edit and preview", then `Enter` | "Your reply", and that the customer gets this text | |
| 14 | `Ctrl` + `End`, type ` You also get a voucher.`, `Tab` to "Preview", `Enter` | The heading "2 sentences have no source" or "1 sentence has no source". You are taken there by itself | |
| 15 | Press `Down` several times | For each sentence "changed, lost its source" or "new, no source", then what it says now, and what it said before if it was changed | |
| 16 | `Tab` until "Send to customer". Do not tick the box yet. `Enter` | That it cannot be used yet, and why: "Confirm the sentences above". **Nothing is sent** | |
| 17 | `Shift` + `Tab` back to "I checked ...", `Space`. Then to "Send to customer", `Enter` | That the box is ticked. Then "Sent to the customer" | |

### F. Large text, and signing out (2 minutes)

| # | Do | You should hear or see | OK? |
|---|---|---|---|
| 18 | Turn Orca off. Press `Ctrl` + `+` until the page is at 200% | Everything is still readable. Nothing is cut off, and you never scroll sideways | |
| 19 | `Ctrl` + `0`. `Tab` to "Sign out", `Enter`. Then `Alt` + `Left` | The sign-in page. Going back shows nothing of the case | |

## The three questions that matter most

1. Did you ever not know where you were, or what to do next?
2. Was it always clear whether a text goes to the **customer** or only to **colleagues**?
3. Did you understand both warnings before you sent the reply?

Write down your answers, the steps that went wrong, and the date. They belong into the [roadmap](../ROADMAP.md#phase-7a-web-app-first-version). Until then, the test counts as not done.
