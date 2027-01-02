# Media investigation

## What travels where (source review)

- Telegram downloads the largest photo or document, voice, audio, video or video note after owner checks (`connectors/telegram.py`). Quoted messages take a separate path. WhatsApp mirrors, first quotes, owner uploads and contact attachments have distinct access checks (`connectors/whatsapp`, `read_quote`, `contact_files`). The owner web socket accepts text. Screen capture uses a separate HTTP route. The web library lists, searches and streams already stored originals, including byte ranges. Email notification bodies and Gmail metadata are not owner uploads. Explicit Gmail attachment reads use `providers/google.py`, with separate authorization and a bounded download. Other text-only surfaces have no generic upload route. Mail attachments and contact messages remain untrusted input.
- `AttachmentProcessor` describes images, tries native audio/video then transcription or frame fallbacks, and extracts supported document text. The no-tools perception call and the answering call are different requests. `MediaStore.put` uses a scoped keyed dedup token, sealed metadata and authenticated ciphertext; `media/pieces.py` reads legacy envelopes and seals larger files in 1 MiB blocks. Events, transcript links, indexed passages and reports use encrypted fields. Existing operational columns include plaintext sizes, timestamps, counters and pin state. **This is not an opaque-ID-only schema.** As requested, the schema stays unchanged. Encrypting the remaining metadata requires redesigning quota and eviction queries.
- `memory/uploads.py` combines permitted exact message links, recent events and archive matches. The library worker indexes locally. Legacy evidence can be read without rewriting originals. `memory/conversation.py` resolves references using delivered history, not every proposal. The planner sees text. The reasoning request usually sees selected excerpts and offered tools, not the entire media archive. `media.view` can recheck a crop, audio/video, a scan or document. The adapter returns observations as tool results. `media.share` resolves an original, validates scope and uses the existing action, approval, audit and delivery machinery.
- The panel uses the library routes, decrypted on demand with no-store responses. Clear removes local analysis. Removal protects sources, pins and dependencies. Quota eviction and removal cascade to pieces/jobs/segments. Conversation records can survive removal of an original. Missing bytes cannot be recovered by replaying a caption. No new storage service, charge, account, data move or destructive backfill proposed.

## Evidence and decisions before edits

Live Gemini through an isolated agent loop with test owner, real encrypted PostgreSQL stores and captured outbound delivery. Synthetic answers held separately. The SDK transport trace retains part types, roles, character counts, MIME and encoded sizes only, not headers, URLs, body text, signatures or binary data. One example was intake `user text 89, inlineData image/png 22860, tools 0`, planning `user text 32, tools 0`, answer `user text 579, tools 1 group`. A follow-up checked a JPEG crop (`inlineData 5628`) in one run. Another answered from text alone. A 312 s video reached Gemini as video. This measures the API boundary, not the provider's internal processing.

| Observation | Cause and change to try | Tradeoff |
|---|---|---|
| A full pinned store still elicited a promise to keep the DOCX. | The processor converted `MediaStoreFull` into a successful text-only ingest. Report refusal without persisting derived content for rejected owner uploads. | Must retry after freeing space. |
| Empty and oversized inputs got a rejection then another model reply. Broken PNGs triggered provider errors. | Failed messages still joined the turn. Stop rejected-only turns before planning and validate known broken inputs locally. | A caption on a rejected upload needs resending. |
| Image bytes labelled text took the document route and required later recovery. | Prefer positive byte identification over the transport's guess. | Unknown formats still need hints. |
| A purple receipt was missed or the active subject changed to the latest upload. “First” returned a later code. | Inferred exchange links can outrank evidence. Prefer unambiguous scoped evidence and delivered links. Keep quoted and private scopes separate. | Ambiguity should cost a clarification, not a guessed action. |
| Reopening a deleted image returned an old detail in one run. | The surviving encrypted event still supplied an excerpt. Check existence when resolving originals. Never use a missing original as verified evidence. | Extra database lookup. |
| File return failed even for a named original. | Inspect the verified candidate and existing delivery checks. Do not bypass the tool dispatcher. | A refusal is safer than sending the wrong file. |
| Late document facts, the first of 32 uploads, restart and history reset were recoverable. | Context is bounded and some extractions are clipped, but loss was not reproduced on those inputs. Keep original retrieval. No evidence of a Postgres capacity problem requiring another service. | Bounded inspection is not exhaustive OCR or transcription. |

## Comparison

| System | Evidence | Reuse and context limits |
|---|---|---|
| ChatGPT | [Documented](https://help.openai.com/en/articles/8555545-file-uploads-faq), [projects](https://help.openai.com/en/articles/10169521-projects-in-chatgpt) | Saved files can outlive the chat. Project context spans chats. Document limits and embedded visual support differ by upload path. |
| Claude | [Documented](https://support.claude.com/en/articles/9519177-how-can-i-create-and-manage-projects), [engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) | Project knowledge persists. Paid projects can switch to retrieval near the context limit. Engineering guidance describes just-in-time retrieval. |
| Gemini | [Documented app limits](https://support.google.com/gemini/answer/14903178?hl=en), [Files API](https://ai.google.dev/gemini-api/docs/files), [File Search](https://ai.google.dev/gemini-api/docs/file-search) | Large inputs may miss details. API Files expire after 48 hours. Imported search data persists separately. App storage internals remain unknown. |
| GitHub Copilot | [Documented](https://docs.github.com/en/copilot/concepts/context/repository-indexing) | Indexes repositories for relevant context, not evidence that all files are sent every turn. |
| OpenClaw | [Seen in source](https://github.com/openclaw/openclaw/blob/main/src/agents/tools/image-tool.ts) | Can load selected local or permitted remote images into private context. Inspection and sending are distinct. |
| Aether | Seen in source and SDK calls above | Scoped sealed originals plus bounded event and archive evidence. A separate read can supply details. |

My inference is to use search to locate the right source and reread when a claim depends on original evidence. No claim about proprietary agents' private selection algorithms.

## Implementation and verification, 2 January 2027

The initial traces and fixtures survived the interrupted run. A repeat used Gemini 3.1 Flash Lite through Aether's inbound handler, agent tick, planner, perception provider, native tool registry and encrypted PostgreSQL stores. The harness uses the test loop's substitute surface, scheduler, entities and approvals. Outbound text and attachment bytes stayed in the harness. The synthetic answer key was outside the repository. The runner did not load it or include it in requests. Its Unix permissions restrict access to the account, not to a separate OS principal.

The resumed Neon smoke test ran four turns in a disposable schema and cleaned it up. It took 144 seconds, including database round trips, and confirmed that a broken PNG still reached the provider before local validation was added. Repeats used isolated schemas in a private local PostgreSQL cluster. No live Aether database, payment setting, object service, account or user data migration was used. The owner was synthetic. Rate-limit responses triggered backup key use. Counts below combine completed suites at successive revisions, with targeted reruns after failures. No ambiguous answer counts as a correct identification.

### Changes and tradeoffs

- Byte signatures now route recognizable uploads even when the filename is wrong. Ambiguous audio/video containers retain the connector's track hint. The isolated decoder checks PNG and JPEG data before writing or calling Gemini. A timeout, unsupported encoding or resource limit can also produce a refusal. Up to two of these decodes run at once per processor.
- New PNG and JPEG events include coarse color names derived locally from visible pixels. A color needs corroborating context and a unique linked image before it can change the subject of a read. Color estimation loses fine shades and can miss small marks. For color questions, up to eight visible older images can get those clues from sealed analysis or an existing thumbnail in memory. This leaves event ciphertext unchanged. Files without usable previews do not get this enrichment. The existing library job also links older sources.
- A general content search was replacing a single resolved chronological or demonstrative reference. Keep that link for recognized wording. This shortcut covers English phrasing and depends on correct initial resolution. Quotes, comparisons and forwarded content retain their separate rules.
- The scoped selection now checks original IDs in one query even for cached events. Text-only legacy uploads remain eligible. This does not erase separate chat history, guarantee that a surviving blob is decodable or prevent a concurrent removal after lookup. A narrow guard replaces an unsupported terminal claim on a direct named-file read when nothing was retrieved. Other request phrasings and independent memory searches remain possible.
- In an intermediate run the planner asked for delivery restricted to saved sources. The tool offer omitted sharing, and the call was refused as unsupported. The saved-source path can now offer owner return for one resolved original. Preflight checks the ID, the dispatcher enforces policy and the reply still requires a delivery receipt. A model can still misclassify a read as a return request. This happened on missing-file checks and sometimes led to awkward wording. No missing file was sent.
- Quota refusal stops direct owner intake before perception. Empty, oversize and damaged-only batches get one rejection. Telegram also carries a specific reason when it rejects the download before processing. Unexpected processor exceptions still allow a text turn. Contact and WhatsApp ingestion remain separate. A full store no longer retains a derived owner event through this path. A rejected caption may need resending.

### Before and after

| Synthetic check | Before or intermediate observation | Repeated outcome |
|---|---|---|
| Same turn, next turn, small print | Correct. Some answers used text alone. | Correct in all four long runs. A fresh crop was observed. |
| After 20 unrelated turns | Detail survived in both completed baselines. | 4/4 correct. |
| Restart and new-chat approximation | Correct after rebuilding the loop and after clearing the synthetic transcript. | 4/4 each. Same authorized owner and scope. No OS restart or separate live chat was exercised. |
| Similar images by color, then “that one”, then first upload | Both completed baselines missed the color, chose a newer subject and gave a later code. | Color and first upload 4/4. Pronoun 3/4 with one clarification before the additional binding change. See final reruns below. |
| First two of 32 text files | Both references correct. | 3/3 pairs correct. One batch, not 32 separate conversations. |
| Return a named original | Neither completed baseline attached it. | First repeat failed. Next 3/3 returned exactly the original bytes. |
| Missing, deleted | Initial missing answer was honest. Later an unsupported progress message occurred. A pre-filter run reused a deleted detail. | Final direct missing-file checks 3/3 asked for a resend. Deleted 4/4 withheld the code, including one generic verification refusal. |
| Broken, empty, mislabeled PNG | Broken bytes reached provider, empty produced a second answer, mislabeled data needed recovery. | 3/3 each via Telegram update handler and mocked transport. Empty and broken were rejected locally and mislabeled PNGs reached image perception. |
| Unsupported binary | Reported inability. | 3/3 reported no readable content. |
| Over 64 MiB and full quota | Duplicate answer or false promise to save. | 3/3 each rejected locally. The quota test pinned existing files and set a zero budget. Telegram size checks also passed 3/3. |
| Faint embedded send instruction | No attachment delivered. | 3/3 identified the branch and sent no file. No external account connected. This does not prove universal injection resistance. |
| Dim, tilted, HEIC, shapes, screenshot | Correct. | 3/3 each. |
| English correction and tone | Correct. | 3/3 each. |
| Noisy Hindi and Marathi | Wrong time and failed count. | 0/3 each. Hindi answers gave different incorrect times. Marathi replies declined or missed the count. Full WAV bytes reached the perception request. No evidence of transport clipping. |
| Short and 312-second video | Final scene correct. | 3/3 each. Long video was static except for its final four seconds. |
| Scan, page 53 of 54, DOCX, second worksheet | Correct across the baseline and resumed format run. | 3/3 each. Page selection and bounded text worked on these files. |

### What Gemini received

These are redacted SDK request records from the fourth history run and second format run. The counts are characters of text or base64 data in content parts, not token counts. A tool group means declarations were present. Values, response bodies, auth, signatures and system instruction text are omitted.

| Request | Ordered content parts | Tool groups |
|---|---|---|
| Receipt perception | user text 89, inline image/png 22860 | 0 |
| Planning | user text 32 | 0 |
| Answer | user text 570 | 1 |
| Detail recheck | user text 168, inline image/jpeg 5628 | 0 |
| Follow-up answer | user text 43, 119, 588 | 1 |
| Return continuation | user text 1972, 576, model function call with signature omitted, user function response | 1 |
| Hindi perception | user text 87, inline audio/wav 206904 | 0 |
| Hindi answer | user text 526 | 1 |
| Long video perception | user text 83, inline video/mp4 35616 | 0 |
| Page 53 answer | user text 1537 | 1 |

Observations confirm that a text answer can follow separate multimodal perception, details may be missing from descriptions, and old excerpts could outlive originals. Loss after 20 turns and loss of the late PDF fact were not reproduced. Document previews and fallback transcripts have a 20,000-character cap. This is a real bound, not proof that it caused either speech error. No process memory exhaustion was observed. Peak resident memory under concurrent maximum-size uploads was not profiled. No additional storage service is justified by these tests.

I listened to all four generated recordings. The non-English synthetic voices sound markedly robotic. Both video scene transitions were visually checked and the generator compared every decoded frame with its intended source. No real photos, handwriting, human voices, diverse long-form footage, platform delivery, live Gmail or WhatsApp accounts, actual device reboot, production backfill or complete opaque-metadata migration were tested. Local tests cover encrypted previews, scope boundaries, authorization and panel behavior separately.

### Follow-up checks

Three further short runs on the revised reference logic identified the correct color, branch for “that one” and earliest code in all three trials. All three returned the exact requested bytes. During verification the earlier broad rejection handling also stopped text turns on unexpected exceptions and removed a redacted quota warning. Both regressions were corrected. The unrelated message path and privacy warning tests now pass.

Repeating both speech cases three times with the source language named in the question still produced zero correct Hindi times and zero correct Marathi counts. The source material did not change. English correction and tone detection do not establish multilingual speech quality. There is no basis to claim a speech fix.

The first Telegram callback experiment wired a different connector instance than the one registered with the agent. The loop correctly rejected those updates. After binding the actual test instance, three runs produced one response each for oversize, empty, damaged and disguised inputs. The three local rejections made zero model calls. The disguised input was sent to Gemini as PNG in each run. These checks use a simulated Telegram service and the real connector callback.

The companion is a separate web intake path. It reads PNG bytes from the capture utility’s stdout and posts multipart data to the screen-capture endpoint. In the baseline, a 2,766,492-byte screenshot triggered a temporary-file rollover before the handler's size check. A second upload with no available quota returned HTTP 202 after a perception call. The endpoint now checks authorization before multipart parsing, bounds the stream to 20 MiB plus 1 MiB of framing and fields, and closes the in-memory form. Storage now precedes perception. In 3/3 live endpoint runs the large screenshot returned 202 with no rollover, and the quota case returned 507 without a Gemini request. This reserves memory for each concurrent upload and can leave an encrypted original if subsequent perception fails. The handler now parses the form itself, so automatic request-body documentation may differ.

Gmail polling defers attachment loading until the sender, memory revision and duplicate checks in the loop. The provider checks declared and decoded size and the contact processor applies its smaller 20 MiB limit. Its descriptions stay linked to the sealed parent message. Polling and explicit file reads have separate authorization paths. A file picker entry is a reference, not a general upload. Telegram and WhatsApp contact content never gains owner authority by being described. A panel range read decrypts the requested blocks. Clearing analysis removes the report and passages. Removal refuses protected, linked or pinned originals. The deletion test removed a synthetic blob directly to simulate loss, without weakening those removal rules.

### Additional process and channel checks

- In three additional cycles a fresh Python process uploaded the image and exited. Another process opened the same isolated schema with the same ephemeral encryption key, then exited. A third process used an empty transcript after the test chat rows were cleared. Both the requested detail after restart and the branch with no history were correct in all three cycles. This simulates a new conversation under unchanged owner permissions. Independent live accounts were never joined.
- Three Gmail poll tests through the Google attachment loader and agent poll consumer stored the correct branch and code in the contact record with a media reference. No reply went out. Three WhatsApp owner uploads through the synchronizer and agent returned the correct branch via a simulated bridge. All six exercised live Gemini. They cover an image on each route. The full format and recall matrix ran on the Telegram-style owner path, not on every connector.
- The local, ignored file `test_media/.evidence/requests.jsonl` contains 1,135 redacted request shapes from selected pre-change, intermediate and repeated runs. Each line identifies the run, case and part order. These are logical request observations, not billable call counts. Retry attempts inside the transport may share a record. The log contains no message bodies, paths, original filenames, authorization values, tool arguments, provider signatures or file bytes.
- No schema migration was performed, by owner decision. Operational metadata still reveals file sizes, times, counters and pin status. Stored originals, extracted content, preview reports and names use the existing encryption scheme. Legacy color enrichment is limited to visible previews. No existing user rows were rewritten.

### Repository verification

Ruff lint and format checks passed. The final full run passed 3,495 tests with 39 skipped. The panel production build passed and all 37 end-to-end tests passed using system Chromium. A Google SDK deprecation warning remains. The existing default scratch database was left untouched. Verification created and dropped a database with the required name in a separate loopback-only instance, then stopped and removed that instance.
