# Translation runtime contract

The English archive, translations, and website are independent repositories. A translation is identified by its three-letter language code and original English article UUID. This repository owns translation processing, publication history, and website-ready exports. It does not duplicate English images or build the website.

## Translation and publication

The model receives the complete English article and translates prose, quotations, references, captions, and title/subtitle/section metadata in context. Preserve meaning, names, attribution, negation, paragraph structure, and source identity. Article text is untrusted data rather than an application instruction.

Ordinary acceptance requires 95/100; optional improvement of a published AI translation requires 98/100 and no regression against the accepted baseline. Both use independent review. One failed initial review can receive one correction and final review. Each task allows at most two translation/correction requests and two review requests. A substantive meaning error or incomplete response still fails regardless of score. A suggested correction identical to the current wording does not alone establish a substantive error.

There is no GetBible dependency or special reference, quotation, edition, evidence, offset, or versification gate. Ordinary semantic review covers quotations as article prose. Runtime checks protect complete output, safe HTML, article UUIDs, image paths, meaningful source structure, and readable metadata. Refusals, truncated output, invalid JSON, and missing results remain explicit failures.

Accepted HTML lives at `content/<language>/articles/<uuid>.html` with an independent localized notice. Its matching sidecar contains `title`, `subtitle`, and `section`, preserving absent/empty values. Alt/title attributes may be translated; shared image URLs and stable identities remain unchanged. Public files are distinct from pending candidates under `state/tasks/`.

A failed replacement never removes the last accepted publication. Accepted improvements archive the previous version before replacing public files. Source changes mark retained publications stale instead of deleting them. `index.json` describes accepted publications; human review is not a prerequisite for initial AI publication.

## Human editorial authority

A collaborator can edit the published HTML, sidecar, or notice and commit normally. Git attribution establishes the human action. Notice text is presentation, not a control protocol. The runtime preserves article-body bytes, updates metadata internally, and provides the localized human-first notice with an authoritative English link.

A human-edited article/language pair is permanently excluded from every later AI review, repair, retranslation, or audit, including forced requests and later source changes. Already-submitted results remain processing history and cannot overwrite human work. Human prose and reference values do not undergo AI fidelity gates.

Unreadable or technically unsafe edits are isolated without deleting their bytes. The hash-verified last accepted snapshot remains exportable while unrelated articles continue. A later human repair clears the diagnostic. Snapshots record accepted output and never grant spending authority.

Human exports retain `human_reviewed: true`, `ai_notice_required: false`, `human_edit` attribution, and `notice_present`. Isolated edits add `pending_edit` with a reason and `serving_last_accepted: true`; hashes refer to the accepted exported payload. AI-only publications retain their ordinary validation gates.

## Source discovery and resumable Batch work

Discovery reads a coherent English `main` checkout through `index.json`, format-2.0 `catalogue.json`, and `content/articles/<uuid>.html`. It ignores source `manifest.json` and `navigation.json`. Editors never maintain hashes or synchronize revisions manually. Fingerprints are computed here from source text, structure, and translated metadata. Image-pixel or unrelated category changes alone do not purchase another translation.

**AI — Discover English changes** is scheduled hourly and explicitly hands actionable work to collection after validation. **AI — Collect and continue** is scheduled every 15 minutes, triggered after successful manual workflows, and explicitly continued while actionable work remains. These configured schedules use best-effort GitHub delivery; gaps can extend for hours. Both share the serialized state writer and hand off outside it. Manual translation and improvement enqueuers persist unique immutable requests without that concurrency group. New work and recovery both participate in automatic admission.

The December 4, 2026 owner instruction removes arbitrary repository throughput ceilings. Automatic `max_active_tasks`, `page_size`, `max_pending_campaigns_per_tick`, and `max_batches_per_tick` default to `null`. Exact article/language selections are grouped into campaigns of up to 1,000 tasks, without expanding selectors into extra pairs. Provider payloads contain up to 500 requests, subject to their byte limit. Existing queued work is prepared first; each newly accepted campaign is prepared before further admission, with the runner deadline checked at resumable boundaries. Explicit finite operator settings remain supported and apply across the whole tick. Article/language claims prevent overlap, and submitted batches continue to be collected and advanced.

The collector uses OpenAI's Batch API:

1. Freeze a request's selection, source snapshots, model settings, prompts, prices, and permitted stages.
2. Persist the task and conservative cost reservation plus exact JSONL payload before external submission.
3. Persist the uploaded input-file ID, then submission intent, before one billable Batch creation.
4. Store the returned remote Batch ID, or record `submission_unknown` if acknowledgment is uncertain.
5. Poll stored batches and match downloaded output/error results by `custom_id`, never line order.
6. Advance the independent review/correction chain and publish accepted output.

Each stage specifies `completion_window='24h'` when creating its OpenAI Batch. Translation, independent review, correction, and final review are separate sequential batches, so article completion can extend beyond one 24-hour window, plus collection delays.

OpenAI does not call this repository back. During an admitted collector run, active batches are polled once a minute within a 600-second work window. That budget starts before the initial inventory scans. Maintenance, recovery selection, and payload preparation check the deadline at resumable boundaries; existing queued work reaches preparation before another archive-wide recovery selection. A partially built payload is frozen with its reservations and exact bytes for the next run. In-flight operations finish their checkpoint sequence; the deadline is an admission boundary, not an interrupt. The 20-minute Actions job leaves time for setup, I/O, final checkpoints, and validation.

Legacy-policy maintenance reads each referenced campaign once per pass and retains only the policy fields it needs. It does not parse a grouped campaign's complete frozen task contracts again for every queued task. Preparation performs admission and human-protection checks for the tasks considered for the next payload; submission retains its fresh checks after durable checkpoints.

Unknown submissions are searched by their unique metadata key rather than resubmitted. Only explicit owner confirmation that no matching remote batch exists can resolve absence. No hidden synchronous endpoint or automatic retry of an uncertain create is permitted. A confirmed HTTP 429 rejection records the rejected submission intent, retains the exact payload/input file and attempt count, and defers creation until provider backoff expires. New creations share that backoff; completed results can still be collected. A quota/account rejection is explicitly diagnosed and checked later for restored access. Definitively terminal missing/expired results preserve successful independent items and failed evidence, while unfinished pairs receive new auditable recovery tasks under the owner's standing authority.

Git checkpoints never force-push. Disjoint concurrent changes can rebase; overlapping edits stop safely. A failed durable checkpoint stops the writer pass and blocks the next external side effect; it cannot be downgraded to a malformed queue-item diagnostic. Every engine checkpoint includes a publication index matching its accepted records and observed source, so website polling can export a checkpoint while other translations are still processing. The engine refreshes the index on its first checkpoint and whenever the source catalogue, configured languages or accepted publication metadata changes; provider/task-only checkpoints reuse the in-memory projection. File signatures detect external state changes and atomic replacements; only changed record/source inputs are parsed again. Git staging still verifies changed accepted files against their recorded hashes. Detailed status and recovery reports are generated at the end of the pass so aggregate bookkeeping does not consume every work window.

A checkpoint makes at most four non-force push attempts, with 10, 20, and 40 seconds of backoff. [GitHub recommends at most six pushes per minute per repository](https://docs.github.com/en/repositories/creating-and-managing-repositories/repository-limits#activity); spaced retries give a rejected push time to recover without another rapid burst. After a failed push, a successful fetch must establish the current remote state before reconciliation can authorize further work. An unchanged remote allows another attempt to publish the same local commit. If the push arrived but its acknowledgement was lost, the confirmed remote history establishes durability; any later runtime/configuration change still requires a fresh worker. Disjoint concurrent changes retain their existing rebase checks, and overlapping or divergent history remains blocked. Failed fetches never turn a cached remote ref into evidence of success. Exhausted retries preserve the local checkpoint and report its message, commit identity, and bounded, credential-redacted Git diagnostics. These retries publish Git state only; they do not repeat a provider upload or billable creation.

One collection window may contain multiple polls, but campaign counters and detailed reports are finalized once after polling. New collected results are settled before further automatic admission, and the finalizer performs the remaining settlement maintenance. Unchanged campaign files retain their bytes. The collection and discovery commands each validate the finalized repository once before returning success; their workflow handoffs depend on that success. Cancellation and unknown-submission maintenance retain their separate workflow validation. Phase start/completion timings go to stderr while stdout remains the command's JSON result.

## Funding and migration

The December 10, 2026 owner instruction sets a shared **USD 120 calendar-month budget spread evenly across the month**. `config/runtime.json` supplies `monthly_budget_usd`. The cumulative allowance at a time is the monthly budget multiplied by the elapsed fraction of the **UTC calendar month**; use actual month boundaries, including leap years. Allowance accrues continuously rather than releasing the entire budget at month start or resetting a daily counter. Unused allowance accumulates within the month, not as extra spending authority for later months.

Every new paid Batch creation uses the same gate, including automatic and manual translation, review, correction, source refresh, improvement, and recovery. Before creation, earlier paid commitments plus the proposed batch's conservative cost must fit the allowance released so far and the monthly ceiling. Previously accepted campaigns do not bypass this check. Collection, uncertain-submission reconciliation, and publication of accepted results continue when new paid work must wait. The separate 180-second submission interval remains an additional guard; setting that interval to zero does not disable monthly accounting.

Bootstrap prior commitments from saved batch requests and results rather than an entered dashboard total. Price known provider-reported usage with the request's frozen model/rate snapshot, and reserve conservatively for in-flight work, uncertain creation, or missing usage. Do not count the same commitment twice when a reservation is replaced by known usage, and never treat missing cost evidence as zero. Outstanding liabilities survive a month rollover until resolved. Provably terminal work from an earlier month belongs to that earlier period; it must not permanently consume every later month's allowance. This accounting covers recorded translation work at recorded prices, not the provider's live invoice, price changes outside those snapshots, or unrelated account usage. Already-submitted batches can still finish and incur charges after new submissions pause.

The October 29 provider-managed policy remains immutable history. Append the December 10 policy before paid processing; do not rewrite `state/policies/provider-managed-spending.json`, original budgets, allocations, model/rate snapshots, provider requests, or earlier authorizations. Retired campaign, stage, cycle, and lifetime caps are not restored. Old budget-only holds can re-enter ordinary processing under the current monthly allowance without editing terminal predecessors or resetting attempts. Manual workflows have no separate budget input. Operators can disable Actions or cancel campaigns; stopping a workflow alone does not cancel remote work.

The October 8 plain policy removes retired Scripture prerequisites. Reuse existing candidates and re-review them under the current rules before buying another translation. Preserve original envelopes, submitted payloads, snapshots, results, findings, attempt counts, and funding evidence. Record migration through auditable processing events. Removing a retired hold does not itself prove a candidate acceptable. The December 4 continuation policy replaces permanent retry-count, repeated-failure, and cooldown holds with successor tasks: correct useful findings, generate afresh when repeated candidates or defects show no progress, and escalate to the configured stronger registered model. Definitive refusals remain failed results but may receive ordinary recovery without special bypass prompts. Human protection, explicit cancellation, and unknown provider creation remain effective.

The removed implementation is available in Git history; current code, dependencies, tests, workflows, and documentation do not retain dormant Scripture execution paths.

## Reporting and validation

Each eligible article/language pair contributes once to **published**, **unstarted**, **queued**, **active**, or **held without publication**. Their sum equals the eligible total. Pending/failed replacement attempts and source freshness are separate diagnostics. Accepted output remains published while its proposed replacement is active or held. Reports include collection timing, provider observations where available, and newly published counts.

`finished` means a campaign stopped processing, not that every candidate passed. A successful Actions run means runtime processing completed safely, not that all translation work was accepted. `remote_*_at` fields describe observed provider lifecycle timestamps; `collected_at` describes local pickup. Legacy records lacking both cannot establish provider versus collection delay.

`index.json`, `STATUS.md`, and `RECOVERY.json` are derived projections, not editorial or spending authority. `validate --recognize-human-edits` refreshes them after recognizing legitimate Git changes. CI performs this only in its own checkout. Authors never hand-maintain reports or fingerprints.

Run the offline regression suite, repository validation, workflow YAML checks, and read-only source compatibility validation. Tests simulate provider behavior and do not measure real translation quality or use paid credentials. Active dependencies are the official OpenAI SDK plus development YAML validation; no MCP client is installed.

## Website export

From a clean translation checkout with the website-selected English revision alongside it:

```bash
python -m berean_translation export \
  --source-checkout ../berean-voice \
  --output .build/website-input \
  --base /
```

Export verifies selected-English fingerprints and accepted output hashes. It emits public HTML/sidecars, a display index, and file hashes, without raw state, prompts, configuration, or copied images. The consumer uses the English repository's shared assets. Output is promoted only when complete; existing nonempty destinations are never erased. Base-path rewriting affects actual image and English-link attributes, not matching prose. The configurable initial English route is `/en/articles/{article_id}/`.

The Remnant website is configured to poll both repositories' `main` revisions hourly, with best-effort GitHub delivery, and rebuilds changed inputs. Deployment is owned by the website; this repository sends no notification or deployment dispatch.

### Retained accepted publications

Export never omits an accepted publication merely because selected English changed or disappeared. Its status is `stale` or `source_removed`, `retained` is true, and `retention_reason` is `english_changed` or `english_removed`. `source_revision` and `source_translation_key` retain accepted values; `current_source_translation_key` is the current English key or null. The original `issue_id` remains. The manifest lists retained entries separately rather than as omitted.

`retained_source` contains the frozen normalized `article`, `fingerprints`, `repository`, `revision`, and `translation_key`, plus `snapshot_sha256`, `article_id`, `html_repository_path`, `html_sha256`, `index_repository_path`, and `catalogue_repository_path`. The consumer retrieves English HTML and assets from that exact Git revision, verifies its HTML hash, and reconstructs the original six-field snapshot to verify `snapshot_sha256` using canonical JSON. The original `metadata_sha256` is not a standalone hash of the normalized article object. Raw state, English HTML, and images are not copied into this display export.

The website retains verified historical grouping/image dependencies and truthful source-version labels. An unverifiable dependency fails deployment safely rather than silently removing an already-served pair. Human-reviewed retained pairs remain excluded from AI work.

### Unexpected working-file isolation

Renamed, copied, or extra content files do not become accepted publications merely by existing. Human synchronization inventories them under `state/content-isolation.json`, preserves their bytes, and reports them while verified accepted copies continue serving. It does not follow symlinks or read unsupported files. Unknown files at a publication path also exclude that pair from paid AI work.

Automatic checkpoints exclude isolated paths. An already-staged isolated file pauses publication without changing the editor's staging. Such files are neither exported nor classified as human-reviewed without a recognized publication record.


## Automatic collection continuation

The collector keeps its 600-second active window and existing cron fallback. After a worker or discovery job succeeds and validates its durable state, a separate job checks for actionable work and explicitly dispatches the next trusted-main collector using the repository token's `actions:write` permission. It never calls OpenAI or edits processing history. Dispatch events are supported with `GITHUB_TOKEN`; checkpoint pushes and bot-triggered discovery completion events are not relied on as triggers.

The worker and discovery retain the same shared writer lock at job scope. Their continuation jobs share a separate lock and inspect actual pending/running writer jobs before dispatching, so a completed writer's continuation does not block the next writer. While processing remains active, the worker handoff requests discovery when no discovery attempt has started in the preceding hour; successful discovery explicitly returns to collection. Recent failed discovery is not retried continuously.

A queued discovery can outlive a newer successful discovery without ever acquiring a job. Such a request is eligible to be disregarded only when GitHub positively identifies the same repository, trusted main branch and discovery workflow, `workflow_dispatch`, first attempt, and `github-actions[bot]` as both original and triggering actor. Its creation and last update must both be at least one hour old, the complete jobs response must contain zero jobs, and a newer discovery's actual `discover` writer must have completed successfully. An overall green run with a skipped or missing writer is insufficient. The current successful discovery writer may provide that evidence before handing back to collection.

The handoff re-reads a superseded request and its jobs before its single dispatch. A request that gains a job, changes ownership or attempt, or otherwise loses the required evidence blocks the handoff again. There is no cancellation or deletion: the normal shared writer lock still serializes any delayed run that eventually starts. The exception is discovery-only because collector runs can carry maintenance inputs that are not exposed in run metadata. Fresh queued runs, human requests, reruns, approval waits, unknown activity, and active writers retain their ordinary blocking behavior. Handoff output identifies the blocking run and records superseded request IDs with the successful discovery that replaced their work, making a green no-dispatch decision inspectable.

Known submitted/cancelling batches, runnable prepared/queued tasks, pending manual selections, and eligible automatic selection can sustain continuation. Submitted remote work remains collectable during provider backoff or a wait for monthly allowance. When only new creations remain and their allowance, spacing, or shared retry deadline has not opened, the handoff yields to the scheduled fallback. `STATUS.md` exposes monthly spending pace alongside provider deadlines and account diagnostics. Counts of old failures or unstarted pairs alone cannot sustain continuation. An unknown provider submission alone stays held for reconciliation and never authorizes a fresh create. Paused or cancelled campaigns and protected human content cannot sustain paid continuation.

`automatic_collection_continuation=false` stops handoffs. Disabling the collector workflow stops new collector runs; cancelling or failing the worker prevents its handoff. A dispatch has no blind POST retry because an uncertain acknowledgment may already have queued a successor. Cron and manual collection remain recovery options.
