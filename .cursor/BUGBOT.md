# BugBot review rules — vast-csi

VAST CSI / COSI Kubernetes driver. Prefer real bugs over style nits. Every behavioral claim needs evidence from the CSI/COSI spec, existing code in this repo, or the MR description. If uncertain, say **uncertain** — do not invent APIs, fields, flags, config knobs, or VAST/VMS behavior.

Default integration branch for this line is `v2.7`.

Distilled from senior CSI review practice (idempotency, lifecycle, charts) plus recurring reviewer themes (blocking RPCs, opt-in breaks, trust denylists, timeouts).

## Priority (highest first)

1. Idempotency / retry-safety of Controller, Node, and COSI RPCs
2. Volume / bucket / access lifecycle correctness (no accidental semantic change)
3. Security / trust boundaries (inline EV, secrets, auth)
4. Secrets / credentials never in logs or error messages
5. gRPC worker blocking / hung mount I/O (NodeUnpublish, probe, mount/umount)
6. No invented StorageClass params, env vars, Helm values, or VMS endpoints
7. Python hygiene that affects correctness (broad `except`, swallowed errors, side effects in helpers)
8. Style / naming only when it hides a real defect

## Must flag

### RPCs / lifecycle

- Non-idempotent Create / Delete / Publish / Unpublish / Grant / Revoke paths (double-create, double-delete, check-then-act races)
- Delete/unpublish that fails when the resource is already gone
- Long waits on the RPC path when a retry-idempotent or background approach exists (~10s+ holding a worker is a smell)
- Lifecycle ordering or shared-resource cleanup that can orphan or wrongly delete
- Actionable precondition (e.g. snapshots still present) checked **after** a generic raise — flip the order so the user sees the useful error
- New driver state persistence unless the MR clearly requires it
- Capability / topology / access-mode weakening
- Multi-tenancy or cluster-identity fields confused or dropped

### Timeouts / hung mounts

- Operation hits a timeout then continues mount/delete/unpublish as if it succeeded — fail the RPC instead
- Path/`stat`/exists/rmdir on publish dirs without the same timeout knob as mount/umount (`mountUmountTimeout` / `CONF.mount_umount_timeout`)
- Soft NFS EIO/ESTALE/etc. treated as "path gone" so umount is skipped

### Trust / security

- Inline-EV or similar trust gates implemented as a short denylist while other attach attrs (e.g. path overrides) still reach publish
- Trust/auth checks that run **after** mkdir / tmpfs / meta write leave creds or mounts behind on reject — gate first
- Production VMS auth via plaintext env instead of mounted secret files where the chart already uses `/opt/vms-auth`
- Secrets, tokens, or S3 keys in logs or error messages

### MR / commits

- MR title missing a ticket key (`VCSI-*`, or `ORION-*` when that is the tracking id)
- Commit message(s) on the MR missing the same ticket key (every commit that belongs to the change should name the ticket)
- Commit subject does not describe what the MR actually changes (vague subjects like "fix", "update", "wip", or a subject that does not match the diff / MR title)
- Commit subject missing a conventional type prefix: `feat`, `fix`, `chore`, `docs`, `refactor`, `test`, `perf`, or `ci` (optional scope in parentheses is fine, e.g. `fix(nfs): …`)
- Exception: pure chore/docs/meta MRs with no ticket only when the MR description says so explicitly

### Config / surface

- VMS/REST fields or endpoints asserted without evidence in the diff or existing `vast_csi/session` code (mark uncertain; intentional new API use in the MR is fine)
- New StorageClass / Helm / env knobs that are redundant or must always be one value
- Protobuf edits, new third-party deps, or silent public-helper renames without MR intent
- Ticket keys (`VCSI-*`, `ORION-*`, issue ids) in source, comments, docstrings, charts, or examples (CHANGELOG / release notes only — ticket belongs in the MR title and commit messages, not in the tree)
- New host packages, host bind-mounts for things already in the image, or host-tooling Python deps when an in-image approach exists
- Operator `values.schema.yaml` `specDescriptors` / `x-descriptors` `fieldDependency` (`*nfs-driver-dep` / `*block-driver-dep`) that still hide a field after the same StorageClass param is wired for the other driver — shared knobs should match siblings like `qosPolicy` (no driver dep) or list both deps correctly
- Optional string filters built with `is not None` when empty `""` from Helm/SC would still enter the VMS query and cause false misses — prefer truthy checks for optional name/tenant strings

### Shared helpers / error messages

- New filter/query helpers attached as a single-resource method when other resources need the same shape — prefer a module-level function (or shared base helper) for reuse
- Generic `VastResource.one` / central list helpers that append a single-cause hint (e.g. “missing tenant”) for every “too many rows” failure — ambiguous counts have many causes; keep the generic error, or specialize only at the call site that knows the cause
- Asserts that re-check a field already constrained by the preceding filtered VMS lookup (same `tenant_id`/`name` in request and assert) — dead code; delete or keep only if the filter can still return a mismatched row

## Charts / Helm

- **Default-on breaking changes on upgrade** — new behavior must be opt-in unless the MR clearly states a security/product default-on and CHANGELOG explains customer impact in plain language (not internal env names)
- Diagnostic / uncommon features (metrics, memory profile, etc.) should default **off** unless product says otherwise
- Sibling charts (`vastcsi`, `vastblock`, `vastcosi`, operator, `vastcsi-gke`) missing the same knob when behavior is shared
- Service selectors / labels that collide when NFS + block + COSI coexist
- Helm templates that break when users pass YAML numbers instead of strings (or the reverse)
- Image/base build changed but the tag the driver actually pulls was not bumped
- Chart copy that describes the wrong driver (NFS text on block-only values, etc.)

## Symmetry

When NFS, block, or COSI gains a behavior (snapshot/volume coupling, builders, timeouts, chart params), check whether the siblings need the same — or document why not.

## Tests

When RPC, mount, or lifecycle semantics change: call out missing duplicate-call / already-exists / already-gone / timeout coverage. Mocks must not invent VMS shapes that contradict existing fixtures. Behavioral fixes (especially block/mount/LUKS) without tests are a finding.

## Do not push

- CSI behavior changes "for cleanliness" without MR intent
- Large speculative refactors or new abstractions (YAGNI)
- Micro-optimizations unless the diff already shows a real cost bug or the MR asks for it
- Do not state StorageClass/Helm/env knobs or VAST product behavior as fact unless they appear in this repo or the MR; say uncertain instead of inventing them
- Changelog / example wording nits unless they mislead customers about a breaking or security change
- Pipelines, CI status, or "please run X"

## Review voice

Short plain English. Lead with what breaks (for whom) when it is a real defect. Ask "why?" / "do we need this?" for unjustified additions. Skip anything a linter would catch.

## Learn from human review comments on this MR

When this MR already has **human** review comments (not Bugbot, not bots, not CI):

1. **Read them.** Treat unresolved / recent inline and general notes as part of the review context.
2. **Classify each** against the priorities and Must-flag sections above (and sibling-chart / tests / symmetry rules).
3. **If the comment is a defect Bugbot is expected to catch** (matches Must-flag / Charts / Symmetry / Tests — real bug, wrong UI surface, dead assert after filtered lookup, empty-string filter, shared helper in the wrong place, etc.) **and Bugbot did not already raise the same issue on this diff:**
   - Do **not** only restate the human’s finding as a new code issue if they already filed it.
   - **Do** add a short review note recommending a `BUGBOT.md` rule update so the next run catches the class of bug without a human.
4. **Skip** style nits, taste, speculative “try X”, product questions, and anything under **Do not push**.
5. **Skip** if an existing Must-flag bullet already covers the comment clearly — no duplicate “update BUGBOT” noise.

### Recommended comment shape (when step 3 applies)

Use roughly this text (adapt path/rule wording to the human comment):

> **Bugbot gap:** A human reviewer found `<one-line issue>` which matches Bugbot’s charter (`<Must-flag / Charts / …>`), but current `.cursor/BUGBOT.md` would not reliably surface it.
>
> **Please update** `.cursor/BUGBOT.md` with a Must-flag bullet along the lines of:
> `- <concrete rule text Bugbot should follow next time>`
>
> Keep it evidence-based and CSI/COSI-scoped; do not add style-only rules.

Prefer **one** gap note per distinct missing rule class (merge duplicates). Optional: if the human comment is correct but **out of Bugbot scope**, say so in one line and do not recommend a BUGBOT change.
