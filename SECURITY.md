# Security

## What this project does and does not touch

AgentSim runs offline. The code under test executes in a separate process with an environment built from nothing, without network, subprocesses or new threads, and the process checks those limits before each session. AgentSim needs no credentials and has no option to enter any.

Recorded cases are data. A case cannot name a Python module, a path outside its own folder or a link. Checksums are verified before anything in a bundle is used.

The demo reads files that ship with it. It accepts no uploads, fetches nothing and executes no commands.

## Reporting a problem

**In AgentSim:** use the repository's private security advisory page, or contact the repository owner directly. Please do not open a public issue for something that could be misused.

**In the MeetStream bridge or another product:** report it to its maintainers, not here. The failures described in this repository concern reliability. None of them was found to expose data or give access to anything.

## Please never send

Meeting recordings, transcripts, API keys, session tokens, or URLs that contain a token. If a secret has already been published by accident, revoke it first and then report where it was.
