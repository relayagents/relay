# ADR-0015: Relay suggests who to ask, from the repository and from team memory

**Status:** proposed · 2026-12-25 · builds on [ADR-0014](0014-communication-suggestions.md)

## Context

[ADR-0014](0014-communication-suggestions.md) answers one question: who should review this pull
request. The more common question comes earlier: "I am stuck on this, who knows about it?" On a
team of a few people the answer is often known. With several projects, new members, and agents
doing much of the work, it often is not.

Two kinds of evidence answer it, and no single place holds both.

- **The repository** says who owns a file and who changed it lately. The agent has it locally.
- **Team memory** says who decided something, who took on a task about it, who reported finishing
  it, and who answered a question on it. Relay has it, and no agent does.

Git history alone misses anyone whose knowledge never became a commit: the person who chose the
dataset, ran the experiment, or set up the server. Team memory alone misses quiet code owners.

## Decision

1. **A new kind on the same tool: `suggest(kind="contact")`.** ADR-0014 planned for more kinds on
   one request and one event. The agent sends a one-line `summary` of what its human needs, and up
   to five short `topics` to look up ("ingest queue", "speaker labels"). Choosing them is the part
   that needs language understanding, and the agent already has it, so Relay runs no model. When
   the question is about code, the agent adds the same `repo`, `paths`, `codeowners`, and
   `authors` as for a review. At least one topic or one path is required. A field that belongs to
   the other kind (`pr` and `policy`, or `topics` for a review) is refused.
2. **Look for the answer before the person.** The skill tells the agent to call `recall` first. If
   the answer is there, nobody needs to be interrupted.
3. **Only events that show someone knows count as evidence.**

   | Event that matches a topic | Who it points to |
   |---|---|
   | `decision.made` | whoever published it, if they named themselves in `decided_by`; nobody for a meeting's decision (ADR-0013) |
   | `action_item.created`, `.updated`, `.closed` | the item's current assignee, dated by the item's last change |
   | `report.posted` | the person who reported, also when their agent did |
   | `question.answered` | the person who answered, also when their agent did |
   | `question.opened` | everyone who answered it, with `question.answered` or with their agent's final reply to `ask` |

   Being asked a question is not evidence, and neither is speaking in a meeting: a transcript
   mentions many things in passing, and speaker labels are optional (ADR-0013). A decision that was
   superseded still counts, because the person knows why it was made, and the reason says it was
   superseded. A name that is not a Relay user is ignored.
4. **Every reason from memory cites its events:** the one that names the topic and, if it is another
   one, the one that ties the person to it, such as a later assignment or the answer. For example,
   `reported "Moved ingest to its own queue" (2026-11-03, evt_...)`. The person can check it, and
   the message to the teammate can say why they are being asked.
5. **The score is a sum of shares, each between 0 and 1**, as in ADR-0014: ownership of the paths,
   recent commits to the paths, and topics. For topics, each one a person has evidence on counts
   1, or one half when their newest evidence is older than 90 days, divided by the number of
   topics asked about. Volume does not count: ten reports on one topic weigh as much as one, so
   nobody rises by posting more. Equal scores, common when one topic is asked about, are ordered
   by who has the newest evidence. The weights and the 90 days are constants beside the code.
6. **Pull requests become a third repository source once the watcher lands** (ADR-0011 decision 5):
   people with open or recently merged pull requests on the same paths. The same source then serves
   `kind="review"`, as ADR-0014 decision 4 planned. It also covers repositories the agent has not
   checked out.
7. **Relay suggests, a person decides.** The reply lists candidates and sends nothing. The agent
   shows its human the top candidate and why, drafts the question, and sends it with `ask` only
   after a yes. The person who asked is never a candidate.
8. **It is recorded as `suggestion.made` with `kind="contact"`.** `needs_review` is empty for this
   kind, and so is `request_via` in the reply. Like every suggestion it stays out of `recall`, or a
   question about a topic would become evidence about the topic.

## Alternatives

- **A separate `who_knows` tool.** A clearer name, but a second tool with the same inputs, reply,
  and event. Agents choose worse as the tool list grows.
- **Ask a model who knows about this.** It would read well, cost a model call per question, and
  could not be checked. It would also be a model call on a person's behalf, which Relay does not
  make (ADR-0002).
- **One vector per person, matched by similarity.** ADR-0014 rejects it for reviewers, and the
  reasons hold: it blurs someone who works in two areas and cannot say why a person was picked.
- **Search by meaning through the workers (`semantic_recall`).** Finds evidence that uses other
  words than the topic. Left out of the first version because it is optional on a node, so the
  same question would rank people differently from one node to the next. The agent can send
  several wordings as separate topics.
- **A stored profile of each member's skills.** It goes stale, somebody has to write it, and it is
  personal data that Relay does not need. Evidence is read from the log at the time of asking.
- **Message the best candidate directly.** Faster, and it would make Relay the thing that
  interrupts people. ADR-0011 keeps messages between people a human decision.

## Limits

- Matching is by words. "GPU quota" does not find "cluster allocation" unless the agent asks for
  both. Words shorter than three letters are not searched, so a topic needs a longer one: "CI" is
  refused, "CI runners" looks for "runners".
- Meeting decisions name nobody (ADR-0013), so they point to a person only through the action
  items that came out of them. Older ones may carry names guessed from speaker labels; those are
  not used.
- GitHub logins and emails are self-declared until the team concept lands (#27). The result is fit
  for a suggestion that a person reads, not for deciding who someone is.
- A question answered by hand, in Slack or in person, leaves no answer in the log, so it points to
  nobody.
- An answer counts even when it says "no idea". The reason quotes it, so the person asking can tell.
- Everyone on the node is a possible candidate until then, whatever project they work on.

## Revisit if

- Agents often come back with nobody although the team knows who it is: add search by meaning.
- The same person is suggested for everything: add a limit based on recent questions to them.
- The team concept (#27) lands: candidates narrow to the project's team.
