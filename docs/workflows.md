# Everyday workflows

## Plan one run

Use `claude-hub launch work` to pin a profile. Use `claude-hub pool -a work,backup --wait 3600 -- --model opus` to choose between two. Pass the model explicitly so the pool can apply model windows. Set an admission ceiling per run with `--threshold`. Inspect the same decision without a reservation using `--dry-run --json`. `claude-hub priority work 2` sets a lower-is-better tie breaker.

## Find a stopping point

Use `claude-hub overview --json` for sessions and recent decisions, `claude-hub sessions --all --json` for PID, job and scratchpad evidence, and `claude-hub tui` for details. Compare the full session ID, working directory and live PID before taking over. History shows observed responses. A completed turn can still leave research unfinished. A start with no terminal event means pending if the process is live, otherwise unconfirmed. Look for background jobs or external effects before retrying.

| Operation | Observable result | Boundary |
|---|---|---|
| `pool --resume ID` | Resolves the shared transcript or job ID and cwd. A live source forks. | A stopped source requests the original ID. Claude must accept the resume. |
| `handoff ID --to backup --fork` | Starts another process with the source ID and `--fork-session`. Existing source children stay in place. | New conversation ID and scratchpad. Existing session-ID task lists are pinned when detected. |
| `handoff ID --to backup --stop-source` | Checks target and transcript before stopping, checks exit, then requests exact resume. | Children can die. Continuity notes are local reminders. Avoid this if a command is still working. |
| `adopt ID --to backup` | Requests a background resume on the target daemon and attaches. Check its roster, job directory and PID. | New worker, no process migration. Failed or ambiguous fork attachment returns failure. Check `claude-backup agents` before starting another job. |
| `switch ID --to backup` | In a loopback fixture, changes the next route without replacing the PID. Verify the next response. | Native subscriptions require a handoff. A route pin is only intent. |

Handoff may auto-stop an idle blocked background worker when no active children are detected. Preview with `--dry-run` and use `--keep-source` to avoid this. Exact resume can reuse the shared scratchpad. Caches and signed model thinking may be lost. No tool call, prompt or partial response is automatically replayed by the native launcher.

## Failure decisions

* Known quota or retry deadlines block admission. Use `pool --wait SECONDS` for a bounded, cancellable wait. A bare 429 can be temporary. A native rate-limit error with no scope stays unclassified. Check native usage before retrying.
* Claude handles native access renewal. An expired or revoked setup credential needs a new setup flow. A failed interactive login needs native sign-in. Check the recovery command shown in the overview.
* A network error, overload, cancellation or partial stream is a stopping point for review. Check the latest assistant and tool records in the working directory's transcript and confirm effects before resuming. The native client may itself retry. The hub cannot observe every internal retry.
* The loopback test router only retries explicitly rejected quota or authentication attempts on eligible alternatives. It forwards Retry-After, transient throttling and overload. An ambiguous POST failure or broken response closes the attempt without replay. Response timing and byte counts describe the local transport.

## Maintain profiles

Use `claude-hub add work`, `claude-hub launch work --login auth login` and `claude-hub remove work` to manage the registry. Removal keeps files unless explicitly asked to delete them. On Windows the generated wrappers are .cmd files. All platforms can use `claude-hub launch`.
