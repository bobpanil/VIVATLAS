# CLAUDE.md

<!-- where-things-live:start -->
## Where things live
- Code: GitHub or Gitea at git@github.com:bobpanil/VIVATLAS.git
- Project data (untracked and ignored files): workspace/apps/VIVATLAS (Windows \\CRGR-SERVER\workspace\apps\VIVATLAS, devbox /mnt/workspace/apps/VIVATLAS)
- Secrets are never in git. A copy of the app secret files is in workspace/_secrets (Hetzner encrypts it)
- Rebuild: clone the repo, install dependencies, then copy the data back from workspace. The rebuild kit step "data" does this
- ~/src is shared by the group dev. Chats are shared in /srv/agent-sessions
- Map of every folder: ~/src/README.md and workspace/README.md
<!-- where-things-live:end -->
