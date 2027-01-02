# Read-loss handling and lower idle polling: status

These are separate, reproducible patches for the diagnostic gateway build. They do not update DUCO firmware. The repository's default gateway and existing distribution remain unchanged by this patch publication.

The supported source sequence is diagnostic build `00a6c9dc000e6820d4f4c9dee95b020ad358fcbf95945ce4a515ff5b61bd9b1d`, read-loss handling `763128fce3f38e20847800bcad42268083e2b74723e48529455d8a4047924a49`, then lower idle polling `176097a79ce89896a3413a15d4856063c733c1aee46025ff0fbbdbde698e5fcb`. Use each patch only with its documented source guard.

## Earlier rejection of explicitly lost read responses

The read-loss patch rejects an explicit `LOG DATA LOST` indication during a read-only exchange instead of waiting for the normal response deadline. It then uses the existing failure and recovery path. Field observations confirmed earlier rejection of these unusable responses.

This changes failure handling; it does not establish or fix the origin of the lost output. The available evidence does not establish a hardware fault, host resource shortage, firmware buffer size, or the meaning of the number in the loss message. Existing write paths, retry limits, response size limits, read pacing and control safety checks remain unchanged.

## Experimental console-log trial

A separate, explicitly approved one-shot `CoreLogLevel 0x10` trial received a framed `Done` response and the normal gateway resumed. The previous mask was unknown, no getter verified the resulting mask, and persistence across restart or power loss was not established. Later `LOG DATA LOST` responses were observed again. The trial therefore cannot be presented as a verified remedy. It is not automatically repeated or included as an initialization command in either patch.

## Lower polling during verified idle operation

The lower-rate patch changes only the pause after a successful measurement when control is verified and its status is `idle`: from 25 to 60 seconds. A complete measurement takes additional time; the first observed ordinary interval was approximately 62 seconds.

Other measurement pauses remain unchanged: 25 seconds in other non-owned states, including checking or unverified operation; 5 seconds during an owned boost; a 1-second follow-up after an observed release; and 5 seconds after a failed measurement cycle. Deadline checks, fresh command preflights, optional-read scheduling safeguards and cache expiry limits remain in place. The independent MQTT control-state heartbeat is unchanged.

This reduces average idle serial traffic while preserving the four-read measurement batch. It can delay humidity-based Home Assistant detection by approximately 35 additional seconds and gives a five-minute humidity-rate calculation fewer samples. DUCO's internal AUTO regulation continues independently. Optional diagnostic and service inventories can take longer to populate or refresh; expired data must still be treated as stale.

The measured interval confirms that the new cadence ran. It is not long-duration acceptance, proof that every Home Assistant automation has been validated at this cadence, or proof that the underlying read-loss issue is resolved.

## Publication boundary

The public patch material contains source, build tools, portable tests and installation safeguards. It excludes private installation reports, household measurements, household device identifiers and network addresses, raw household logs, and vendor application or firmware binaries. Installation and diagnostic success must be reported separately from sustained fault-free operation.
