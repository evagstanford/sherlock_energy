# Security Q&A

Answers to the questions reviewers ask most about the Sherlock Energy MCP server.
Details are in [AUDIT.md](AUDIT.md) and [DEPLOY.md](DEPLOY.md).

As of 2026-12-10 · Brian Chivers, Eva Geierstanger (SDSS Center for Computation)

- [Purpose and status](#purpose-and-status)
- [Ownership](#ownership)
- [AI and data flow](#ai-and-data-flow)
- [Identity and access](#identity-and-access)

---

## Purpose and status

The server is in **beta**. We are working with UIT to make it an approved connector.

It lets Stanford researchers ask an AI assistant (Claude, ChatGPT, Claude Code) about the
efficiency and energy use of their own Sherlock jobs. It has five read-only tools and cannot
submit, change or cancel jobs. It runs on Google Cloud Run at
<https://stanford-sustainable-compute.stanford.edu>, with Stanford Google sign-in.

---

## Ownership

The SDSS Center for Computation owns and runs every part of the service.

| Component | Owner |
|---|---|
| Nightly export job on Sherlock | Brian Chivers, SDSS Center for Computation |
| Upload key (service account for the data bucket) | Brian Chivers, SDSS Center for Computation |
| Google Cloud project | SDSS Center for Computation |
| Audit logging | SDSS Center for Computation |
| Security monitoring (Wiz) | SDSS Center for Computation |

---

## AI and data flow

An AI vendor sees a researcher's job data only if that researcher connects their own AI app
to this server.

- **Opt-in.** Nothing is sent to an AI app for researchers who don't use the server. When
  someone connects it, their AI app receives only that person's own jobs.
- **AI-written code.** The code was written with AI assistance. Brian Chivers and Eva
  Geierstanger reviewed it.
- **User responsibility.** Researchers are responsible for their own jobs, whatever tools
  they use. The server only reads data. It suggests `#SBATCH` changes, and the researcher
  decides whether to run them.

---

## Identity and access

Access is controlled by SUNet access: users sign in with their Stanford Google account, and
each tool answers only for that user.

- **SUNet ID.** The server takes the SUNet ID from the part of the email address before
  `@stanford.edu`. That matches the SUNet ID for most users. Some users have an alias as their
  address instead. An alias can never be another person's SUNet ID, so an alias user can't
  see anyone else's jobs; they just won't find their own.
- **Sessions.** A sign-in lasts up to 30 days.
- **Personal tokens for Claude Code on Sherlock** (`/cli`) last 30 days and can be cancelled
  at once. The token is saved in the user's home directory (Claude Code's config and shell
  history), which other users can't read.
- **Network.** The `run.app` address is closed. All traffic goes through
  stanford-sustainable-compute.stanford.edu.
