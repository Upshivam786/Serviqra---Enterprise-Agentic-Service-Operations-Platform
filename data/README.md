# Sample data

Everything in this folder is made up for development and tests. None of it is real, and none of it may be shown to real customers.

| File | Holds |
|---|---|
| `customers.json`, `orders.json` | Invented customers and orders, loaded by `python -m app.cli seed` |
| `policies.json` | **Sample policies, not real company policy.** Real ones must be supplied before real use |
| `policy_questions.json` | 40 invented questions about the sample policies. They help to choose the lowest accepted score of the search |
| `policy_questions_2.json` | 56 more, written later, with spelling mistakes and near misses. Half of them, picked at random, measure the search and are never used to adjust it |
