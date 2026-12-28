# Sample data

Everything in this folder is made up for development and tests. None of it is real, and none of it may be shown to real customers.

| File | Holds |
|---|---|
| `customers.json`, `orders.json` | Invented customers and orders, loaded by `python -m app.cli seed` |
| `policies.json` | **Sample policies, not real company policy.** Real ones must be supplied before real use |
| `policy_questions.json` | 40 invented questions about the sample policies. They help to choose the lowest accepted score of the search |
| `policy_questions_2.json` | 56 more, written later, with spelling mistakes and near misses. Half of them, picked at random, measure the search and are never used to adjust it |
| `draft_cases.json` | 60 invented cases with labels for measuring AI drafts. The owner checked every label on 28 December 2026 and corrected nine (`checked`). Half of them tune the instructions; the half `final` is never used for that |
| `draft_documents.json` | Three invented documents with hidden instructions, only for measuring drafts. Never import them for real use |
| `draft_cases_review.csv` | The same 60 cases for the person who checks the labels. See the [README](../README.md#checking-the-example-cases) |
