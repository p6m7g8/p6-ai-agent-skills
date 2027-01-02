# Repo groups

A group is one local folder that holds a git checkout for each of several GitHub repos, all under one GitHub owner.
The group has no single `owner/name`, so no pull request can be opened from it. Map it to `owner/*` instead:

```json
"repos":  { "dotfiles": "~/src/dotfiles" },
"github": { "dotfiles": "some-owner/*" }
```

## How names are made

`config.parse` lists the group folder once. Each direct subfolder that is its own checkout (it has a `.git` folder)
becomes the repo `dotfiles/NAME`, with that folder in `realm.repos` and `some-owner/NAME` in `realm.github`.

- The group itself stays in `realm.repos` but has no `realm.github` entry, so no write can go to `*`.
- A symlinked subfolder, a `.git` that is a link or a file, and folder names that do not fit the repo name rule
  are skipped.
- Nothing is run and no git command is called. Only folder names are read.
- Use the expanded name everywhere: `fleet submit REALM "title" "words" --repo dotfiles/NAME`.
  Submitting to `dotfiles` alone works, but its jobs cannot ask for a pull request.

## Each job starts from `origin/HEAD`

A job starts from that checkout's `origin/HEAD`. If a checkout has none, run `git remote set-head origin --auto` in
it.

## Limits

- The list is read when a process starts. A repo cloned later appears after `fleet down REALM` and `fleet up REALM`.
- A configured repo whose name equals an expanded one (`dotfiles/NAME`) is an error, as is a missing group folder
  or a group with no checkouts.
- Only `owner/*` is allowed. Any other `*` is refused, and so is a checkout in a deeper folder.
- Realms may not share a GitHub project. A group `owner/*` in one realm overlaps every repo of that owner in
  another realm, in any letter case. The folder overlap rule still holds.
