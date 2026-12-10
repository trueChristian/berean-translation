# Berean translation

Translate the complete English articles from [`trueChristian/berean-voice`](https://github.com/trueChristian/berean-voice) with OpenAI's Batch API, review their meaning and language quality, and publish accepted translations for the [Remnant website](https://github.com/trueChristian/remnant.truechristian.church).

**Ordinary translations pass at 95/100. Optional improvements to published translations pass at 98/100.** These scores are review rubrics, not measured percentages of accuracy. English remains authoritative. A complete, technically valid translation that meets its threshold and preserves the source meaning becomes available immediately, with the localized AI notice.

**Scripture matching is retired from translation processing.** The AI translates quotations and references as part of the complete article. There is no GetBible prefetch, Bible-edition requirement, exact quotation alignment, quotation-offset contract, or special Scripture publication gate. The website's Scripture modal owns retrieval from the selected Bible edition. Read [the current processing and migration policy](docs/plain-translation-runtime.md).

## Automatic operation

The scheduled discovery workflow reads current English `main`, finds new and changed articles, and queues authorized work. The collector submits and polls OpenAI batches, receives completed results, advances independent review and bounded correction, publishes accepted translations, and resumes eligible failures. OpenAI does not call this repository back; GitHub Actions polls it.

All twenty configured languages participate. **New paid work shares a USD 120 calendar-month allowance, released evenly throughout the month.** This owner instruction of December 10, 2026 applies to translations, source refresh, reviews, corrections, recovery, manual requests, and already accepted campaigns. The runtime accounts for saved paid work automatically; no current dashboard total is hardcoded. Historical budgets, allocations, usage, exact request/result bytes, and attempt history remain auditable.

Discovery and collection share one serialized state writer. Manual requests persist unique immutable queue files, so concurrent requests are not lost to GitHub's limited pending-run concurrency queue. Submitted batches can run concurrently. Unknown submissions are reconciled by their stored submission identity and are never blindly resubmitted.

The owner's instruction enables continuous processing toward publication within the released monthly allowance and a configurable interval between new paid batch creations. Automatic active-task, admission-page, per-tick campaign, and per-tick batch limits remain `null` by default. Exact article/language selections are grouped into campaigns of up to 1,000 tasks and provider batches of up to 500 requests, subject to payload size, model context, provider limits, and the runner deadline. Admission and submission are interleaved so the provider can start work before the archive is fully admitted. Pair claims still prevent overlap with manual or existing work.

## Workflows

Only five workflows are active:

| Workflow | Responsibility | Schedule or trigger |
| --- | --- | --- |
| **AI — Translate articles** | Select an issue, languages, and models; persist a translation bundle. | Manual dispatch; free preview is the default. |
| **AI — Discover English changes** | Discover upstream English changes, queue automatic work, and explicitly hand it to collection. | Scheduled hourly at minute 3, collector handoff, or manual dispatch. |
| **AI — Collect and continue** | Submit authorized work, poll results, validate/correct, publish, recover unfinished candidates, and perform explicit maintenance. | Explicit worker/discovery continuation while work remains; scheduled every 15 minutes as a fallback; successful manual workflows; published human edits; manual dispatch. |
| **AI — Improve translations** | Review existing publications against English with stronger models; validate accepted replacements at 98. Saved unpublished candidates use the ordinary 95 threshold. | Manual dispatch; free preview is the default. |
| **Translation runtime checks** | Run offline regression tests, dependency contract checks, and repository/source validation. | Pull requests, pushes to main, or manual dispatch; no paid requests. |

The specialized repair and Scripture-inspection workflows and their runtime dependencies have been removed. Git history preserves the previous implementation; durable paid requests, results, and allocations remain audit records.

These are configured schedules, not guaranteed start times. GitHub delivers scheduled runs on a best-effort basis, and gaps can extend for hours.

## Run production work

1. Merge the reviewed implementation into `main`. Production workflows use trusted `main`; a pull request does not activate them.
2. Ensure the repository Actions secret **`OPENAI_API_KEY`** is set and Actions can commit runtime changes with `contents: write`. Manual enqueuers and discovery do not receive the OpenAI secret.
3. Run **AI — Discover English changes** for immediate pickup. Its validated handoff starts **AI — Collect and continue** when work is actionable. Their configured schedules remain fallbacks; start times remain best effort.
4. Read [STATUS.md](STATUS.md) and [RECOVERY.json](RECOVERY.json) for publications, primary progress counters, batches, reported usage, and specific holds.

New manual requests default to **dry_run=true** and have no separate budget input. A preview makes no paid requests for that selection; it does not suspend other previously requested work. Select **dry_run=false** to process the selected bundle under the same monthly allowance as automatic work. The owner can disable repository Actions or cancel individual campaigns when needed. Stopping a workflow does not cancel batches already accepted by the provider.

### Adjust submission pace

`config/runtime.json` sets `monthly_budget_usd` to **120**. The allowance accrues continuously from the start of each **UTC calendar month**, in proportion to elapsed seconds and the actual month's length. A 31-day month therefore releases about **USD 3.87 per day**; a 30-day month releases **USD 4.00 per day**. The full monthly amount is not available on the first day.

A new paid batch must fit the released allowance after accounting for earlier paid work and outstanding reservations. Saved result usage is priced with the request's frozen rates; in-flight or uncertain work retains a conservative reservation. When prior spending is ahead of the month's pace, new paid submissions wait for sufficient allowance. Collection, reconciliation, and publication of accepted results continue. Models, independent review, correction, escalation, and the 95/98 acceptance thresholds retain their quality requirements.

This accounting covers this repository's recorded translation work at its saved prices. It is not a live provider invoice and cannot account for unrelated account usage. Batches already accepted by the provider can still finish and incur charges. See [funding and migration](docs/runtime-contract.md#funding-and-migration) for month boundaries and historical accounting.

The separate `batch_submission_interval_seconds` setting remains **180 seconds** by default. Set the repository Actions variable **`BEREAN_BATCH_SUBMISSION_INTERVAL_SECONDS`** to a nonnegative whole number of seconds to adjust that minimum spacing without a code change or PR. An unset or blank variable uses the runtime configuration; **`0` disables only the interval, not the monthly allowance**. Both discovery and collection expose the same interval variable to their writer and handoff jobs. Durable attempt timing survives restarts. When only new submissions waiting for allowance or their next interval remain, automatic continuation yields to the scheduled fallback.

### Choose articles and languages

Use the language dropdown for one code or **all**, or override it with a comma-separated **languages** list such as `afr,deu,spa`. Registered language-tag aliases are accepted. Duplicate aliases for one language are rejected.

The issue selector supports **next**, **all**, **outstanding**, and **custom**. Supply comma-separated issue `source_id` values or UUIDs from `STATUS.md` or `state/source.json` in **issues** to override that preset. **next** selects the first catalogue issue with eligible work; it does not infer chronology from a seasonal label. Up to 1,000 article/language tasks can be selected in one manual request; automatic exact-pair groups continue through the whole archive without a total selection limit.

Manual translation and its independent reviewer default to **gpt-6-luna**. Optional improvement and its independent validation default to **gpt-6.1-sol**. Models, context limits, and rates are frozen from `config/models.json` at acceptance. Existing accepted requests retain their original paid authorization, models, and history.

## Translation, review, and improvement

The normal path is a translation, independent review, and publication at 95. A failed review can receive one correction followed by final review. At most two translation/correction requests and two reviews are submitted per task. If that task remains unfinished, automatic recovery creates a new successor task and continues until acceptance, explicit cancellation, human ownership, or an unresolved external prerequisite. Historical attempt counts are never reset. The model receives the complete English article, context-preservation instructions, and configured terminology guidance. It must preserve meaning, negation, attribution, names, references, headings, paragraphs, images, captions, notes, and metadata; it must not summarize or invent.

Each stage is submitted with a `24h` Batch completion window. Translation, review, correction, and final review use separate batches, so completing an article can span multiple windows plus collection delays.

There is no special Scripture acceptance layer. Ordinary meaning review still checks quotations as article prose. Basic technical checks still reject incomplete responses, unsafe or malformed HTML, changed article identities or image URLs, missing substantive content, refusals, and invalid JSON. A score at the threshold does not excuse a substantive meaning error. Contradictory no-change reviewer findings are not automatically treated as substantive rejection evidence.

Existing held candidates are reconsidered through the plain-translation policy. Saved candidates receive review before paying for another translation. Useful review findings drive correction; repeated unchanged candidates or defects trigger a fresh translation. Recovery starts with the registered `gpt-6.1-sol` settings and escalates repeated failures or known refusals to the registered `gpt-6-astra` settings. Truncated or incomplete responses receive more output room, bounded by the selected model's capability. Retired Scripture holds no longer require editions or evidence. Recovery preserves original requests, candidates, paid attempts, and findings. Every successor still needs ordinary validation and independent review.

Optional improvement compares the existing accepted translation with original English and uses the 98 threshold. The current public translation remains available while a proposed replacement is processed. An accepted improvement archives the previous version and replaces the public files; a failed improvement leaves the previous publication available. Human-edited pairs remain permanently protected from AI replacement.

## Accurate progress

Each eligible article/language pair contributes to one primary category: **unstarted**, **queued**, **active**, **held without publication**, or **published**. These categories account for the eligible total without counting one pair twice. Counts of upgrade attempts and historical failures are separate diagnostics; a failed newer attempt does not turn an accepted publication into an unfinished pair. Source freshness is reported explicitly rather than relabeling a retained stale translation as current.

Reports include collection timing and provider state. A successful collector run means the runtime completed its work safely, not that every translation was accepted. A submitted Batch can remain processing between polls. Compare provider completion observations and local collection times only when both are recorded; historical entries without those observations cannot establish their delay.

## English editing and website compatibility

English editors change HTML and canonical catalogue metadata in `berean-voice` and commit normally. They do not regenerate manifests, maintain hashes, or copy revisions into this repository. Discovery reads `index.json` and the format-2.0 catalogue, ignores source `manifest.json` and `navigation.json`, and computes translation-owned fingerprints from a coherent English checkout.

The translation output remains `content/<code>/articles/<original-uuid>.html` with its matching `.json` sidecar. The sidecar contains translated `title`, `subtitle`, and `section`, preserving absent or empty values. Images remain shared `/images/articles/<uuid>-<sequence>.<ext>` URLs. Standard accessibility attributes such as `role` and `aria-labelledby` are accepted and preserved exactly. No English articles, images, website, or database are duplicated here.

Accepted publications are retained when English changes or disappears, with truthful stale/source-removed status and their original source provenance. A source refresh does not remove the last accepted publication while its replacement is pending. Existing UUIDs, language codes, export structure, and the Remnant consumer contract are preserved.

| Language | Folder | Website language tag | Direction |
| --- | --- | --- | --- |
| Mandarin, Simplified Chinese | `cmn` | `zh-Hans` | LTR |
| Hindi | `hin` | `hi` | LTR |
| Spanish | `spa` | `es` | LTR |
| Arabic | `ara` | `ar` | RTL |
| French | `fra` | `fr` | LTR |
| Bengali | `ben` | `bn` | LTR |
| Portuguese | `por` | `pt` | LTR |
| Indonesian | `ind` | `id` | LTR |
| Urdu | `urd` | `ur` | RTL |
| Russian | `rus` | `ru` | LTR |
| German | `deu` | `de` | LTR |
| Dutch | `nld` | `nl` | LTR |
| Afrikaans | `afr` | `af` | LTR |
| Swahili | `swa` | `sw` | LTR |
| Korean | `kor` | `ko` | LTR |
| Italian | `ita` | `it` | LTR |
| Hebrew | `heb` | `he` | RTL |
| Modern Greek | `ell` | `el` | LTR |
| Swedish | `swe` | `sv` | LTR |
| Norwegian, Bokmål | `nob` | `nb` | LTR |

The website owns route spelling, language switches, and Scripture modals. Languages are not equated with national flags. The [Remnant website](https://github.com/trueChristian/remnant.truechristian.church) is configured to poll both source repositories' `main` revisions on an **hourly**, best-effort schedule, rebuilding when revisions differ from the last successful deployment. No translation-repository notification token or website dispatch is required.

## Human editing

A human collaborator edits published HTML or the title/subtitle/section sidecar and commits normally. The collector recognizes Git attribution, preserves the edited article body, updates internal metadata, and protects the pair from every future AI review, repair, or retranslation. Notice wording is presentation, not an authorization protocol. The runtime supplies the localized human-first notice with an English link and no public reviewer name or model version.

A technically broken working file is preserved and isolated with a diagnostic. Its hash-verified last accepted copy remains exportable while unrelated work continues. No model call repairs human edits. Uncommitted or bot-authored changes cannot claim human review.

## Recovery and maintenance

The collector automatically resumes unfinished translations using saved candidates and stronger recovery models. Historical budget-only holds, retry-count ceilings, and cooldown stops are reconsidered without changing their original records. New work and recovery both use the shared monthly submission allowance. Repeated failure changes the next strategy rather than permanently retiring the article. Explicit owner cancellations, protected human content, and genuinely unknown provider creation remain respected and visible.

Confirmed provider rate-limit rejections retain the exact prepared request, uploaded input file, and attempt count. The collector observes provider retry timing and shares backoff across new creations while still collecting submitted batches. Provider quota/account restrictions have a specific diagnostic in `STATUS.md` and retry later to detect restored access. When only deferred creations remain, continuation yields to the scheduled fallback until the delay expires instead of repeatedly starting idle workers. Timeouts and server errors whose creation outcome is uncertain follow reconciliation instead.

Use **AI — Collect and continue**, operation **cancel**, with a campaign ID to stop that campaign's unsubmitted work and request cancellation of submitted batches. Existing publications remain intact. Cancellation retains task history and allocations; it is not a refund. An interrupted historical acceptance is closed through this same cancellation path, not by deleting records.

For **submission_unknown**, collection reconciles the persisted unique submission key with provider batches. Only after confirming that the provider created no matching batch should an owner choose **resolve-absent** with the internal batch ID and explicit confirmation. Slow processing alone does not establish absence.

Checkpoint pushes are never forced. A failed push is reconciled against a fresh remote read: if the commit already arrived, processing can continue; if remote `main` is unchanged, the same checkpoint receives bounded retries with backoff. Disjoint Git changes can rebase; same-file conflicts and concurrent runtime changes stop the writer. Git errors identify the checkpoint and retain a bounded, credential-redacted transport diagnostic. A checkpoint that still cannot be confirmed blocks the next external side effect, and failed Actions runs retain recovery artifacts.

## Export and development

From a clean translation checkout with the website-selected English revision checked out alongside it:

```bash
python3 -m berean_translation export \
  --source-checkout ../berean-voice \
  --output .build/website-input \
  --base /
```

The exporter verifies source fingerprints and accepted publication hashes, emits compatible HTML/sidecars plus display metadata, and never exports raw processing state. It refuses to erase an existing nonempty output directory. Use the actual Pages base path where applicable. The initial notice's English route is configured by `config/runtime.json.english_route`.

Python 3.11 or later is required. The collector installs the official OpenAI SDK from `requirements.txt`. Development adds YAML validation through `requirements-dev.txt`; there are no MCP or GetBible dependencies.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
python -m berean_translation validate
python -m compileall -q berean_translation tests
```

Tests use artificial source articles and simulated provider responses. They do not produce live translations or spend money. Real local bare-Git tests cover checkpoints, concurrency, conflicts, and human attribution. Production commands require trusted `main`, a durable authenticated origin, and `--publish`:

```bash
python -m berean_translation tick --discover-only --publish
python -m berean_translation tick --no-discover --publish --wait-seconds 600 --poll-seconds 60
```

A successful collector automatically dispatches its next cycle while submitted batches, runnable queued tasks, or eligible archive work remain. During continued processing it requests discovery after an hour without a discovery attempt, so new English is noticed without depending only on cron. Successful discovery explicitly hands work back to the collector. Both handoffs run after validation, outside the shared state-writer lock, and check actual writer-job activity so a finished writer's handoff cannot block its successor. The existing collection and discovery schedules remain fallbacks. Handoffs do not submit AI requests themselves.

An automated discovery request that remains queued without any jobs must not block the chain forever after newer discovery has succeeded. The handoff can disregard that superseded request only when it is an untouched first-attempt bot dispatch, both its creation and last update are at least an hour old, and a newer discovery writer has actually completed successfully. It rechecks the old request before dispatching. Fresh requests, human-triggered runs, reruns, approval waits, collectors, and actual active jobs remain blockers. The decision records the blocking run or the superseded request and its successful replacement; it does not cancel runs or change translation history.

Set `automatic_collection_continuation` to `false` to stop self-continuation, or disable **AI — Collect and continue** in Actions to stop all future collector starts. Canceling a worker prevents its continuation; submitted provider batches can still finish. Failed validation stops the chain, and isolated holds or uncertain submissions alone do not keep it running. A failed handoff is visible in Actions; the next scheduled or manual run can recover.

The positive collection wait budget includes the initial inventory scans and yields at resumable boundaries. Existing queued work is prepared before another archive-wide recovery selection. An in-flight operation finishes its durable checkpoints, and prepared batches retain their exact payload and reservations for the next run. Every checkpoint keeps the publication index current; detailed reports are finalized once after the polling window, followed by one repository validation before the command succeeds. Actions logs show elapsed time for collection, final reporting/checkpoint, and validation. Unknown submissions do not keep a runner alive by themselves. Read-only source compatibility checks use `python -m berean_translation discover --check-only`.

See [AGENTS.md](AGENTS.md), [the current processing policy](docs/plain-translation-runtime.md), and [the retained publication/export contract](docs/runtime-contract.md#retained-accepted-publications).
