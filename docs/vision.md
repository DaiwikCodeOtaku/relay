# Where Relay is going

Coding agents are getting good at producing changes. A person still has to decide whether to believe them. Relay is an attempt to make that decision smaller and better informed, without taking it away.

This page keeps three things apart: what works today, what will not change, and what nobody has settled. The last part is the longest.

## What works today

- Work passes through separate roles, and code decides who goes next.
- Relay runs the project's tests itself, on the exact commit. A task closes as completed only when that run passed and every review it needed judged that commit.
- Steps, verdicts, test results and decisions are events in a local ledger, chained by hash. The reports and test logs are ordinary files beside it.
- Accepting a high finding, closing without proof, accepting changed tests, making a task less risky and aborting are the owner's. Relay refuses them to an agent's session, as far as it can tell the two apart.
- Roles can run on different providers.

[known-limits.md](known-limits.md) says where each of these falls short.

## What will not change

- It runs on your machine, with no account and no service.
- Evidence beats a role's word, whichever model is behind it.
- The owner decides what gets built, accepts the serious risks, and ships. Relay does not push, merge or deploy.
- When Relay cannot tell, it stops and says so.
- Small enough to read. A feature has to earn its upkeep.

There are no dates here, and nothing below is promised.

## Open questions

### How much supervision is needed?

Relay stops at fixed points. Some stops are worth it and some are a person clicking yes. We do not know which are which, because Relay does not measure whether a stop changed anything. What would you record to find out? When has a role earned fewer stops, and what should take that back?

### What makes evidence good enough?

A passing suite shows that the tests passed. It does not show that they test what was asked. Relay runs new tests against the old code to see them fail, which catches some empty tests and misses others. Could each acceptance criterion point to something that was observed? How do you show that behavior which should not have changed did not?

### When does a review stop being true?

Today a review is for one commit. That is easy to trust and wasteful: a commit that only adds a test asks for the review again. A looser rule saves time and opens a hole. Where is the line, and can code draw it?

### Would an agent with a history do better work?

A role Relay launches starts fresh. That costs time, and it also means no old mistake is carried forward. Would a reviewer that remembers a project catch more, or only repeat itself? The comparison to beat is a fresh agent handed the same notes. It may be that this is not worth building.

### Can watching be worth your time?

The record is complete and dull. It should be possible to follow a run the way you would follow a good engineer thinking aloud: what changed direction, what is in doubt, what was thrown out. It must stay optional, and it must never pass off commentary as proof.

### Where does human judgment stay essential?

Taste, intent, and accepting a risk on someone else's behalf look like they do. Checking that the tests ran on the right commit does not. Much of the interesting work is in between.

## Taking one on

Pick a question and make it smaller. A case where Relay gets it wrong, a measurement, or a prototype that fails in an instructive way will move it further than a complete design. Open an [issue](https://github.com/netdevjamie/relay/issues) with what you have. [CONTRIBUTING.md](../CONTRIBUTING.md) covers the rest.
