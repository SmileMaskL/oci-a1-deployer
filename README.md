# Single A1 deployment

A small deployment utility that prepares one Ubuntu ARM host on an existing Oracle Cloud Infrastructure network. It uses an owner-operated private GitHub issue journal to coordinate multiple deployment clients. The public repository contains the tool and synthetic tests. It contains no personal deployment profile.

## Behavior

* The standard Linux runner executes the offline tests before opening any provider connection. The manual workflow validates access and the planned machine without sending a creation request.
* Only a scheduled first attempt from the owner at the reviewed main commit may provision a host. Forks, changes to main and pull requests confer no deployment authority.
* In UTC+9, primary checks run at minute 49 of even hours. A follow-up at minute 19 of the next hour checks the same window for a missed start. Both share one concurrency group and the same private journal with other clients. A delayed follow-up cannot claim the start of a new window. A pending or accepted request only permits status checks. The calendar provides 24 checks but permits at most 12 claims each day.
* Both actors must agree on the journal, the fixed private IP, the network policy, the time window, the two-hour minimum interval since the last completed request, the 12-claim daily limit and the OCI retry token. The journal uses UTC+9 dates. Repeated throttling increases the delay up to 24 hours.
* The public workflow uses the private repository only for metadata, policy and journal access. It never needs to start a private job. Keep the original workflow enabled as an owner-controlled stop switch. If a slot is at most 90 seconds early, the runner can wait within the same slot and re-read the journal before claiming. A lost submission response is never a reason to submit again.
* Each request requires two inventory checks across compartments, an empty compute and volume inventory, an Osaka home region, a restricted SSH source, a pinned public key and startup script, and a verified Ubuntu ARM image. The only shape is A1 Flex with one OCPU, 6 GB RAM and one 50 GB boot volume.
* An unavailable subscription API may be accepted only for the specific missing-subscription response with an explicit, time-limited free-account and exclusive-use declaration. Other billing errors stop the deployment. Never enable this path for an account with unknown or other consumption. This is not a billing control.
* After acceptance, later runs only check the recorded machine. Unknown submission results remain locked. Inspect the provider console before resolving an ambiguous result. Running status requires a matching instance identifier and configuration. Initial host fingerprint verification stays with the owner.
* A new receipt triggers up to six read-only status checks over about one minute. An instance still pending after 30 minutes triggers a review notice on the next check. A recorded successful mobile notification suppresses repeated notices.
* Optional mobile notifications use a random topic. Only generic availability and attention notices leave the private journal. Anyone with the topic can read and publish messages. Never trust messages containing access links or credential requests.

## Operator notes

Use a dedicated deployment identity, one narrowly scoped token for a private issue journal and repository secrets. Keep deployment authority disabled until a manual read-only check succeeds. The journal token needs issue read/write and read access to contents, workflow metadata and variables. The standard workflow token has read-only contents permission. Never grant other users write access to a repository with deployment secrets.

The check uses the PROFILE, PRINCIPAL, SIGNING_KEY and LEDGER_ACCESS secrets and optional PHONE_TOPIC. REVIEWED pins the source revision. AUTO must equal single for automatic deployment. NOTIFY accepts private or mobile. The journal integration requires an existing reviewed baseline. This tool is not configured for a new account by default.

For local tests use Python 3.12 with the pinned dependencies on Linux and run `python -B -m unittest -q`. Scheduled execution can be delayed or disabled by the hosting provider. Do not count successful checks as evidence of host availability.

Use an optional `review_after` date to remind the owner to check the public schedule before the repository inactivity cutoff. A second reminder is due seven days before the profile expires. Reminder markers use the last verified baseline issue without changing its body. If private journal access is lost, the workflow can check the previous public run status to limit repeated attention notices. A disabled or missing runner cannot send a notice.
