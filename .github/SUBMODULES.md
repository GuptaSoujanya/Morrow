# Recover a failed Morrow submodule bump

**Incident:** The latest `Bump Morrow` job checked in each of the three child repositories returned HTTP 401. GitHub rejected all three notifications before they reached Morrow. Rotate the invalid child credentials; retrying the same token or editing workflow YAML won't fix them. These failures didn't test the parent credential.

## Which repositories participate?

On a push to child `main`, `bump-morrow.yml` sends `submodule-updated` to `GuptaSoujanya/Morrow` with the child repository and commit SHA. The parent's [Bump submodules](workflows/bump-submodules.yml) workflow checks every entry in [`.gitmodules`](../.gitmodules), not just the sender. It pushes one commit to Morrow `main` per changed pointer.

| Path in Morrow | Child repository (branch `main`) |
| --- | --- |
| `froned-dashbord` | `GuptaSoujanya/Morrow-frontend` |
| `morrow-api` | `GuptaSoujanya/Morrow-api` |
| `hunt` | `GuptaSoujanya/Morrow-hunt` (private) |

Studio isn't in `.gitmodules`. An old Studio pointer is not a fourth submodule to sync; don't restore it or grant token access to Studio.

## Diagnose the child `notify` job

| Log from “Ask Morrow to bump its submodules” | What to do |
| --- | --- |
| `Secret MORROW_BUMP_TOKEN is not set` | The secret is empty or unavailable to this child. The job stopped before making a request. Check its Actions secret name and repository access. |
| HTTP **401** | The secret was nonempty, but GitHub rejected it. Replace the invalid value; the status alone can't distinguish an expired, revoked, or incorrectly copied token. |
| HTTP **403** | Read the response. Check access to the **destination** repository, Contents permission and applicable organization policy or approval. If rate limited, wait rather than granting more access. |

## Rotate the right secret

An authorized maintainer updates `MORROW_BUMP_TOKEN` under **Settings → Secrets and variables → Actions → Repository secrets** in each affected child. If an organization secret supplies it, update that secret and check its selected repositories and any same-name repository override. Check Morrow's own secret separately; replace it too if it uses the retired token. Never print a value or paste it into a workflow, issue, or run input.

| Use | Minimum access |
| --- | --- |
| Child notifies Morrow | Fine-grained token with **Contents: read and write** on `GuptaSoujanya/Morrow` for [repository dispatch](https://docs.github.com/en/rest/repos/repos#create-a-repository-dispatch-event). The child job does no checkout, even in Hunt. It needs neither child Contents access nor Actions write. |
| Parent checks out Morrow and pushes pointers | Morrow's own `MORROW_BUMP_TOKEN` needs **Contents: read and write** on Morrow, with an identity allowed to push to `main`. Don't bypass branch protection to recover. |
| Parent or local maintainer fetches private Hunt | Fetching requires **Contents: read** on Hunt, not write. A developer's checkout uses their own authorized access; a pointer in Morrow grants none. The parent's default `GITHUB_TOKEN` doesn't grant cross-repository private access. |

A fine-grained PAT applies its Contents setting to every selected repository. To avoid granting Hunt write access with Morrow's write token, keep that token scoped to Morrow and use the verified SHA fallback below. Track the replacement's expiry and retire superseded tokens after checking their other consumers.

## Sync safely and verify recovery

1. **Test the repaired path.** In each child, one at a time, start a fresh **Actions → Bump Morrow → Run workflow** on `main`, or observe the next push to `main`. Don't replay a stale run: its SHA can move an unreadable child's pointer backwards. A successful `notify` means GitHub accepted the dispatch (HTTP 204, no body). Confirm a corresponding **Bump submodules** `repository_dispatch` run in Morrow before testing the next child.
2. **For a manual catch-up**, use **Morrow → Actions → Bump submodules → Run workflow** on `main`. This can push directly to `main`; it's not a preview. Leave **both** `repository` and `sha` blank to fetch all readable children. If Hunt can't be fetched, enter **both** `GuptaSoujanya/Morrow-hunt` and the full 40-character lowercase SHA independently confirmed at the tip of Hunt's `main` by someone with read access. Stop if the SHA can't be verified. The parent tries every fetch first and trusts the matching SHA only if that fetch fails. A manual parent run doesn't test child secrets.
3. **Verify the published pointers.** Check the parent log for `skipping it this run` and payload fallbacks. A green run, even “Every submodule is already current,” can hide a skipped child. On Morrow `main`, compare each of the three recorded submodule SHAs with its child `main` tip at sync time. Expect a `ci(<path>): bump submodule to commit <sha>` commit for each changed pointer and no commit for a match. If `main` advanced meanwhile, verify the newer run rather than restoring an older SHA.
