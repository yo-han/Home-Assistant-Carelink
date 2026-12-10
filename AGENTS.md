# Agents

## Review

Every pull request gets a review from a clean agent session, and the owner's review app posts it: an approval or a request for changes, plus the check `review` on exactly the reviewed commit. The app runs from `.github/workflows/review.yml` and `tools/review/`.

To ask for a review, start a session that does not know the conversation that built the change, and give it only the PR number. It reads the PR, writes its findings to `review.md`, and posts them:

```bash
gh workflow run review.yml --ref develop -F pr=<number> -F sha=$(gh pr view <number> --json headRefOid -q .headRefOid) -F verdict=approve -F body=@review.md
```

Use `-F verdict=request_changes` when something blocks. Ask again after every push: the app refuses a commit that is no longer the PR's head. A PR that touches `.github/` or `tools/review/` is never approved by the app; a maintainer reviews it.

These review files come from a shared template (`yo-han/dotfiles`, `templates/review/`). Change them there, not here.
