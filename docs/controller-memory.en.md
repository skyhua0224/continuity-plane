# Controller continuity and scoped memory

Version 2, Alpha56. [中文](controller-memory.md). Restores working style and approved knowledge without copying native accounts, tokens, full sessions or discovered directory trees.

## Start

```bash
continuity controller start --project-id demo --member alice --format brief --max-output-bytes 4096
```

The `controller-start/v1` packet combines handoff revision/plan/next action/pending decisions, effective profile, approved private memory, repository knowledge, conflicts and an instruction boundary. It does not scan the repository or launch providers. Use `handoff show` for fresh task and worker observations.

If required context exceeds the budget, status is `needs-expansion` and no ACK is written. A complete current packet may be acknowledged with `--ack-revision REV --profile-sha256 SHA`; this means delivered, not understood or approved.

## Scopes

| Data | Location | Effect |
|---|---|---|
| Project conventions | committed `.continuity/controller-profile.json` | defaults and locked fields |
| Member preferences | owning machine private-memory profiles | global then project, subject to project locks |
| Approved knowledge | private approval; explicit export to `.continuity/knowledge/` | human-reviewed Git data |

Profile fields are `language`, `report_format`, `report_triggers`, `question_policy`, `tool_preferences`, `model_preferences` and `integration_base`. They grant no tool, merge, deployment, account or credential permission. Host and current project instructions prevail.

```bash
continuity profile set --project-id demo --member alice --patch-file profile.json --expected-revision 0
continuity profile show --project-id demo --member alice --format brief
```

`--public-only` reads repository defaults for shared server/SSH contexts. Private profiles and records stay on the owning host.

### Decisions and visibility

The session's `CONTINUITY_ASSIGNEE` makes memory approval and revocation decisions; when it is unset, the `member` is used. The `channel` and session ID only describe where a decision came from and do not change its actor. Workers and reviewers cannot read member-private memory or approve or revoke records. `--public-only` does not read private records.

## Records and sharing

```bash
continuity memory note --project-id demo --member alice --record-id report-style \
  --kind preference --scope private-project --source user-instruction \
  --text 'Report conclusion first, then verified, unverified and pending items'
continuity memory adopt --project-id demo --member alice --record-id report-style --expected-revision 1 --reason 'Explicitly adopted for this project'
continuity memory notes --project-id demo --member alice --format brief
continuity memory share --project-id demo --member alice --record-id report-style --expected-revision 2 --reason 'Shared team convention'
```

Records begin as candidates and only enter a packet after adoption. Revocation and expiry remove them. Sharing writes a content-hashed file for human review; it does not stage, commit or publish. Different members and projects remain scoped. Same-OS-user agents require host sandboxing; ignore rules are not access control.

The start packet deduplicates by stable `record_id`: an approved member-private record wins over a repository copy with the same ID. If the text conflicts, the private record is injected and the ID is reported once in `memory_conflicts`. Shared files retain `source_record_id`, `source_revision` and the source member. For that source member, revoking, expiring or changing the private source stops injection of the old copy; other members may continue to receive the reviewed committed copy until it is removed or expires.

When a shared copy carries source-binding fields, Continuity checks the source member's private revision, approval status, expiry and consent. Revoking, expiring, withdrawing consent or rewriting the private record stops that copy for the source member; other members continue to receive the reviewed repository copy. Older shared copies without source-binding fields are trusted as reviewed repository data and are not checked against a source member. With `--public-only`, the caller's own bound shared copies are skipped because private records are unavailable for checking; other members' shared copies remain readable.

Memory supports controller continuation. It is separate from the project State audit and makes no bi-temporal or time-travel query claim.

## Project memory: decisions, designs, promises, facts

The controllers of a project share one append-only file, `projects/<id>/memory.jsonl` (mode 0600, 2 MB at most, the last line of an id wins). It is separate from the member-private memory above, has no adoption step, and no entry authorizes a merge, push, deploy, database migration or deletion. Workers and reviewers cannot write it and never see quotes.

The MCP tool `continuity_remember(items=[…])` records several entries per call. The CLI counterparts (the examples are invented):

```bash
continuity memory project add --project-id demo --scope client.overview \
  --text 'The overview page uses a large image' --quote 'use a large image on the overview'
continuity memory project add --project-id demo --kind promise --scope host \
  --text 'Deliver the widescreen draft' --expires-at 2027-01-31T00:00:00+08:00
continuity memory project list --project-id demo
continuity memory project show --project-id demo --id D001
continuity memory project search --project-id demo --query 'overview image'
```

| Rule | Behaviour |
|---|---|
| `said_by=owner` | The quote must appear verbatim within a single quotable range of a stored owner message of this project. Otherwise the entry stays `inferred`, keeps the quote and explains why. A quote under 4 characters also needs a message reference, must be the whole message and contain a letter or digit. When the message arrives, the controller must check the context and record the entry again. It never changes to `owner` automatically |
| `--replaces` | The old entry becomes `superseded`; a near-duplicate without it returns the old entry for judgement and overwrites nothing. An entry that is not the owner's but replaces the owner's is marked "(inferred, replaces the owner's D001)" in the summary and list; while it is live the replaced entry cannot be restored unless the same call settles it |
| Changing an owner entry | Lowering it, ending it or giving it an expiry returns a note |
| Hedged quote | Stored as `unclear`; only a later plain owner quote makes it `active` |
| Expiry | Past `expires_at` an entry leaves the summary and the default `list`; `search` still returns it, marked `expired`; wording such as "for now" requires `expires_at`. Hedged and temporary wording is matched from a word list and can miss |
| Secrets | Likely credentials and long random strings are refused; record where to get them |

`search` covers everything the project remembers: entries, stored owner messages and answered panel questions. Each hit names its kind, id, time, speaker and state (`superseded`, `expired`, `unclear`, `done`; a message or answer that no entry cites is `unrecorded`, never confirmed as a decision). One message can hold several decisions, so it is never `active` itself: a cited one is `recorded` and lists its entries with their states, and entries that match the query stand in its place. Entries of one message, with what replaced them, form a group: when a closed one is listed, the ones that still hold come before it and the limit cannot drop them. At most 8 hits by default. A superseded one only appears behind what replaced it. Ranking is BM25 over Chinese character pairs and Latin words, computed in process without an index. Workers and reviewers find entries only.

Register the other names of a thing with `continuity memory add --alias`; any one name finds the others. When a query has a registered name and some text uses it, a text that only shares pieces of the name is no hit for those pieces. A two-character Chinese name counts as the name only when one side is an edge, punctuation or a function word, so it does not match across a word boundary; a few uses next to content words are missed for the same reason.

When a message the owner typed into a controller session has an explicit back-reference ("last time", "we discussed", 「之前说的」「按刚才」「还记得」; a bare "that" does not count) and the project's memory file has content, one fixed line is added to the prompt: look up the thing meant with `continuity memory project search` first, and ask the owner if two answers fit. Nothing of the memory is read at that moment and no candidate is guessed; quoted and pasted text does not count; workers and reviewers get no line.

Replay your own questions against the search (prints numbers only; one `{"query": …, "expected_ids": […]}` per line, an empty list when nothing is right; run it as a controller):

```bash
python3 tools/evaluate_memory_search.py --data-root DIR --project-id demo --cases cases.jsonl
```

A controller sees a summary of at most 2.5 KB at session start and after compaction: open promises, unclear entries, entries that are not the owner's yet replace the owner's, the last 10 decisions, the designs the owner approved and the designs not yet confirmed; `controller start` returns the same. The summary comes after the notices about blocked cards, ended workers and rule or quota changes and only takes the room they leave. Unclear search results say "not settled, do not implement". With no entries the output is unchanged.

`memory project import --decisions FILE --messages FILE` imports curated decisions and the messages that hold their quotes. It only lists what it would write unless `--apply` is given; running it again changes nothing. If one row is refused, nothing is written: correct the file and repeat.

### Store and check owner messages

Storage is off by default. Run the project's wake relay (`controller wake-relay`) on the session host. Bind the T3 thread through the controller wake target or a valid lease. As the controller, turn on storage for the project on the state host:

```bash
continuity memory project capture --project-id demo --on
continuity memory project capture --project-id demo
continuity memory project audit --project-id demo
```

At most once a minute, the relay opens the local T3 database read-only. It collects only messages that T3 identifies as sent by the user from the web or mobile client since you turned storage on. It deduplicates by T3 message ID and stores the time, redacted text, quotable ranges and whether the message has attachments, not their contents.

Before redaction, the relay excludes pasted blocks, quote lines starting with `>` and both the label and target of T3 reply links from quotable ranges. The text stays in the message. A passage selected from an answer is stored as `>` lines; the owner’s comment on it can be quoted. If the relay can’t identify a T3 reference reliably, it excludes the entire line from quotes. Templates filled in by T3 buttons count as typed text when the owner sends them.

The relay replaces suspected credential values with `[redacted]`. The state host checks again before storage. The check covers a line with a credential word such as “password”, `token` or `pass:`. It also covers the next nonempty line if the first line leads into it, for example by ending in a colon, or if that next line is a single string with a digit. When a panel question mentions a credential, or the answer has a long string that mixes upper case, lower case and digits, only an answer that exactly matches a listed option is written to project memory automatically. You can quote text on either side of a marker separately. A password made up of letters alone can look like an ordinary word and may be stored unchanged. Don’t send credentials.

**Source limits:** The relay can’t distinguish a script using T3’s own interface from the owner if T3 records the same client attribution. Bind only controller threads. The relay excludes T3 subagents and checks native session IDs against registered workers and reviewers. That check can’t identify an unregistered session or one without a native ID.

The relay skips approved guest messages (`guest`) and messages with unknown sources or fields. Even client messages with relay markers such as `continuity:` are skipped and counted as `relay_marker` to keep forwarded text out of owner quotes.

For queued messages the relay keeps only IDs and reads the latest text once the run starts. `waiting` counts IDs still to check. A recorded start time counts even if the run later stops, fails, is cancelled, rolls back or restarts. Cancellations before the run starts count as `cancelled`. Once stored, a message keeps its original text even if T3 later edits the same ID, including after requeuing it.

The relay tracks up to 100 queued messages per host and thread. In `audit`, `missed_ids` lists up to 50 recent message IDs for runs with no clear start evidence (`unconfirmed_run`), messages over the queue limit (`queue_limit`), or messages over 16 KiB (`too_large`). Check these IDs in T3 and record missing decisions manually.

An option the owner selects or an answer they type in the owner panel can create an `owner` entry. The controller’s answers and decisions left to the controller (such as “As you see fit”) count as `controller-for-owner`. The controller’s account of a chat answer isn’t an owner quote. An unclear entry keeps its quote. Confirmation must come after both the entry and the original message.

The prompt reminder reads only cached information. If it names `inferred` entries, check the meaning and record them again with `continuity_remember`. Each `audit` lists up to 20 stored messages not yet referenced by an `owner` entry, most recently stored first.

The cursor (read position) for each host and thread advances only after the state host confirms the write. After an outage, the relay resumes from that position for records still in T3. In `audit`, `not_stored` reports pending or unconfirmed writes, unknown or moved threads, unreadable or oversized records and failed answers (`answer_failed`). It isn’t a count of lost messages. The relay skips attachments without text, messages over 8,192 bytes and records over 65,536 bytes. Memory redaction doesn’t change the answer saved by the question system or the prompt forwarded by the remote hook.

Run `continuity memory project capture --project-id demo --off` to stop storage. Existing records remain. Turning storage back on skips the interval when it was off. With storage off everywhere, this feature makes no T3 queries or additional remote calls.

## Native notes

Native interop is read-only candidate ingestion. Consent binds member, project, local provider origin and exact Markdown/text files. Continuity does not discover directories, follow links or read auth/settings/config/session/rollout/history/secret/token sources.

```bash
continuity memory grant --project-id demo --member alice --consent-id notes-v1 --provider codex --source-file /owning/profile/note.md
continuity memory ingest --project-id demo --member alice --consent-id notes-v1
continuity memory consent-revoke --project-id demo --member alice --consent-id notes-v1
```

After one grant, `controller start` on the owning machine incrementally refreshes those exact files automatically; no repeated manual ingest is required. An unavailable source is reported without blocking plan recovery. Imported material remains candidate lessons and never becomes executable instruction. Native writeback, cross-host transfer and sharing require separate authorization. As of Alpha56, Continuity still does not mutate native files or claim bidirectional writeback. Private MCP access is disabled by default; an owning local stdio server may set `CONTINUITY_PRIVATE_MEMORY_MCP=1`, with no other-member override. Shared servers use public-only context.

Native revocation is persistent: an unchanged file remains revoked, while a changed file preserves the revoked history and creates a new candidate revision; it never silently becomes approved. Only a controller/operator may adopt or revoke. Workers, reviewers and sessions carrying `CONTINUITY_TASK_ID` are refused. Decision history records the actor, channel (`cli` or `mcp`) and any available session identity.

## Handoff and failures

`handoff write` saves declarations quickly; `handoff show` computes current facts, while `--auto` generates observation candidates. `--capture-member alice` stores a private profile snapshot on the member's host outside shared handoff.

Inbox archive moves only acknowledged messages to recoverable per-ID files, preserves unread messages and suppresses duplicate resend. Observed quota/rate/capacity failures pause the exact origin/model; unknown quota resets do not trigger automatic retry or invented availability.

```bash
continuity dispatch-health show --project-id demo --format brief
continuity dispatch-health clear --project-id demo --provider codex --model MODEL --reason 'Reconciled against a newer observed run'
```

Reservation errors report job, owner, time and duplicate/stale type. `task batch-update --file` processes at most 50 revisioned items, stops on first failure and is not a cross-Issue transaction.

Acceptance checks observable continuation: same next action, reporting/question/tool habits, no repeated answered questions and no candidate/expired memory treated as approval. Model internal state is not claimed identical. Memory cannot broaden external authority, transfer human ownership or replace Issue/PR authority.
