## Git Rules — STRICT
- ALWAYS use native git for ALL commits and pushes
- NEVER use mcp__github__ tools for committing or pushing
- Use mcp__github__ ONLY for: PRs, Issues, GitHub Actions
- Write commit messages to a temp file, then: `git commit -F <file>`
- NEVER use --no-gpg-sign flag

# Cycles strict rules
- yaml API specs always the authority
- always update AUDIT.md files when making changes to server, admin, client repos
- maintain at least 95% or higher test coverage for all code repos

## Blog posts
- For every Cycles blog post, follow the [blog workflow](.agents/skills/blog/SKILL.md) through an independent Claude review and a `SHIP` verdict on the final draft.

# Build
- Install: `npm install`
- Dev server: `npm run dev`
- Build: `npm run build`
