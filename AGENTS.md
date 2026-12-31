# Ace Organization: Agent Instructions

This public repository holds the Ace organization profile and shared GitHub
workflows. Anything written here is visible to everyone.

- Keep content public-safe. Never add internal operating rules, names of
  private repositories, client or creator data, finances, credentials, or
  access arrangements.
- Profile numbers stay rounded and describe Ace from the outside.
- Reusable workflows must stay pinned to exact releases. Callers reference
  them by full commit SHA.
- Every change goes through a pull request reviewed under `CODEOWNERS`.
- Ace's full working standard lives in the private shared agent kit and is
  installed in each private repository.
- Profile copy, workflow text and pull request text go through Ace's two
  writing checks, in order: `simple-english`, then `humanizer`. Keep the
  text plain and free of AI phrasing.

## Test every workflow until it works

This covers every new or changed workflow and script in this repository.

1. Run each one the way it will really run and read its result. A saved file or a passing syntax
   check is only a start.
2. A test run must not publish, message anyone, delete anything or change access. Use a dry run or a
   test branch.
3. If it fails, fix the cause and run the same test again until it passes.
4. For a scheduled or triggered workflow, read one run it started by itself before calling it done.
5. If it was not tested or still fails, say so in the pull request.

## Ace Queue

Use Ace Queue to request priority for your own pull request. Run
`python3 .github/ace_queue.py claim PR_NUMBER` when asked to prioritize a
change now. Check `python3 .github/ace_queue.py status` before making a
change ready or merging. Use `python3 .github/ace_queue.py finish RUN_ID`
to end your request. Keep every review and check in place.
