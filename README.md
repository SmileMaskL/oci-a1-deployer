# Single-host OCI deployment

A small deployment utility that prepares one Ubuntu Arm or AMD host on an existing Oracle Cloud Infrastructure network. It uses an owner-operated private GitHub issue journal to coordinate multiple deployment clients. The public repository contains the tool and synthetic tests. It contains no personal deployment profile.

## Behavior

* The standard Linux runner executes the offline tests before opening any provider connection. The default manual workflow validates access and the planned machine without sending a creation request.
* Only first attempts by the owner on the reviewed main commit are eligible. Forks, changes to main and pull requests confer no deployment authority. Each job checks the remote head before using deployment credentials.
* A single UTC cron checks every five minutes, including overnight. GitHub may delay or omit runs. A short wait of up to 90 seconds is followed by a fresh read. No missed attempts are replayed.
* Local and scheduled clients share one private sequence. A definitive capacity failure permits the next attempt five minutes after completion, with no daily reset or cap. Throttling imposes a shared delay of 2, 4, 8, 16 or 24 hours. Unknown submissions stay locked. Only one reviewed deployment may be active.
* Preserve legacy entries at the migration boundary. Both clients reserve the same next issue number and compute the same OCI retry token. A concurrent writer may retire only its own unused claim. Routine capacity failures stay in the journal without additional mentions or mobile messages.
* Keep the private workflow as a stop switch with its old executor disarmed. Both clients require the shared mode binding and the reviewed private revision. A scheduled run cannot start a timer. A separate fixed appointment requires an explicit, unexpired authorization.
* Each request requires two inventory checks across compartments, an empty compute and volume inventory, an Osaka home region, a restricted SSH source, a pinned public key and startup script, and an official Ubuntu 24.04 image matching the requested architecture. The shared claim number chooses A1 Flex (one OCPU, 6 GB) on even claims and fixed E2.1.Micro on odd claims. Both plans use a single 50 GB boot volume. The manual validation checks both plans without creating either.
* A second clock may send an owner-authenticated workflow_dispatch with purpose heartbeat. It cannot choose the machine, region, branch, startup script or timing policy. Use a single-repository Actions token and disable response retention. The default dispatch remains read-only. Both clocks share concurrency, one journal and one provider idempotency key per claim. Five minutes is a minimum after completion, not a guarantee of capacity or start time.
* An unavailable subscription API may be accepted only for the specific missing-subscription response with an explicit, time-limited free-account and exclusive-use declaration. Other billing errors stop the deployment. Never enable this path for an account with unknown or other consumption. This is not a billing control.
* After acceptance, later runs only check the recorded machine. Unknown submission results remain locked. Inspect the provider console before resolving an ambiguous result. Running status requires a matching instance identifier and configuration. Initial host fingerprint verification stays with the owner.
* A new receipt triggers up to six read-only status checks over about one minute. An instance still pending after 30 minutes triggers a review notice on the next check. A recorded successful mobile notification suppresses repeated notices.
* Optional mobile notifications use a random topic. Only generic availability and attention notices leave the private journal. Anyone with the topic can read and publish messages. Never trust messages containing access links or credential requests.
* A configured appointment also reports its actual outcome, including capacity limits and skipped work. A verified online notice satisfies the same request. Later checks can recover a missing receipt for up to twelve hours. Push acceptance does not prove the phone displayed it.

## Operator notes

Use a dedicated deployment identity, one narrowly scoped token for a private issue journal and repository secrets. Keep deployment authority disabled until a manual read-only check succeeds. The journal token needs issue read/write and read access to contents, workflow metadata and variables. The standard workflow token has read-only contents permission. Never grant other users write access to a repository with deployment secrets.

The check uses the PROFILE, PRINCIPAL, SIGNING_KEY and LEDGER_ACCESS secrets and optional PHONE_TOPIC. REVIEWED pins the source revision. AUTO must equal single for automatic deployment. NOTIFY accepts private or mobile. The journal integration requires an existing reviewed baseline. This tool is not configured for a new account by default.

For local tests use Python 3.12 with the pinned dependencies on Linux and run `python -B -m unittest -q`. Scheduled execution can be delayed or disabled by the hosting provider. Do not count successful checks as evidence of host availability.

Use an optional `review_after` date to remind the owner to check the public schedule before the repository inactivity cutoff. A second reminder is due seven days before the profile expires. Reminder markers use the last verified baseline issue without changing its body. If private journal access is lost, the workflow can check the previous public run status to limit repeated attention notices. A disabled or missing runner cannot send a notice.
