## [2.0.0-rc.1](https://github.com/disafronov/django-telegram-q2/compare/v1.1.2...v2.0.0-rc.1) (2026-12-02)

### ⚠ BREAKING CHANGES

* **telegram:** run ACK cleanup as a separate stage before delivery
* **telegram:** configure intake debounce and ACK reaction per Bot
* **telegram:** a token that belongs to another Telegram bot than the bound
telegram_bot_id is refused. A different Telegram bot needs its own Bot row; a
record is never moved between bots.

Signed-off-by: Dmitrii Safronov <dhameoelin@gmail.com>
* **telegram:** accept_telegram_update returns an IntakeResult literal instead
of a boolean.

Signed-off-by: Dmitrii Safronov <dhameoelin@gmail.com>
* **telegram:** callback query Jobs are acknowledged with answerCallbackQuery
instead of the configured reaction, and they no longer carry an automatic
reaction cleanup in raw_output.

Signed-off-by: Dmitrii Safronov <dhameoelin@gmail.com>
* **telegram:** text starting with "/" is no longer discarded. A command is
recognised by its bot_command entity, so "/text" without the entity is now an
ordinary debounced message, while entity-marked commands reach
Worker.process as native Update objects instead of being ignored.

Signed-off-by: Dmitrii Safronov <dhameoelin@gmail.com>
* **telegram:** a bot accepts no events until getMe succeeded once after the
upgrade, because commands cannot be matched and a replaced token must not
process events under a stale identity. Run migrate and let telegram_setup
complete one cycle before expecting intake to resume. The package now requires
aiogram >= 3.34, whose getMe result reports the active usernames.

Signed-off-by: Dmitrii Safronov <dhameoelin@gmail.com>
* **telegram:** Jobs created outside the package (direct ORM inserts,
fixtures) must set ack_finished_at before the worker will process them, and
raw_output may contain the appended reaction removal.

Signed-off-by: Dmitrii Safronov <dhameoelin@gmail.com>
* **telegram:** Job.reply_target is renamed to Job.chat_id (BigIntegerField,
negative values allowed), Job.reply_to_message_id is renamed to
Job.message_id, and Job.user_id, IntakeBuffer.user_id are new non-null
fields. Migration 0008_subscriber_fifo aborts when telegram_job or
telegram_intakebuffer still has rows, because the sender and message
identifiers were not stored before and cannot be derived. Archive or
delete those pipeline rows before migrating, as already required by
0004_aiogram_update_payloads.

Signed-off-by: Dmitrii Safronov <dhameoelin@gmail.com>
* **telegram:** Worker.process returns tuple[list[TelegramMethod] | None, str | None] instead of a text raw_output. Job.raw_output is now a JSONField of serialized methods, Job.delivery_cursor and JobAttachment are added, and documents.py/automatic HTML/Markdown/plain-text response formatting are removed. Migration 0005 aborts on legacy non-null raw_output; archive or delete old jobs first. See README 'Upgrading to 2.0'.

Signed-off-by: Dmitrii Safronov <dhameoelin@gmail.com>
* **telegram:** Worker.process signature changed from raw_input: str to updates: list[aiogram.types.Update]. Job.raw_input is now a JSON list and IntakeBuffer.text was replaced by IntakeBuffer.updates. Migration 0004 refuses to run while legacy text rows exist; archive or delete them first. See README 'Upgrading to 2.0'.

Signed-off-by: Dmitrii Safronov <dhameoelin@gmail.com>

### Features

* **telegram:** accept commands and callback queries at intake ([28a23e7](https://github.com/disafronov/django-telegram-q2/commit/28a23e76f4167041b0e94835d7352a88ba8450a8))
* **telegram:** acknowledge callback queries without a reaction ([7da17fe](https://github.com/disafronov/django-telegram-q2/commit/7da17fe83fa157cf7b34b1e3226e2254d13f3bde))
* **telegram:** bind each Bot record to one Telegram bot id ([93609cf](https://github.com/disafronov/django-telegram-q2/commit/93609cf22e847f394317d8fd30d9f5a11397c04d))
* **telegram:** configure intake debounce and ACK reaction per Bot ([6605155](https://github.com/disafronov/django-telegram-q2/commit/66051550de0c01c73efe543782aa96f07ae834ff))
* **telegram:** enforce per-subscriber FIFO processing and delivery ([f42d43a](https://github.com/disafronov/django-telegram-q2/commit/f42d43a264f5151e362f720c179494a6337bb569))
* **telegram:** identify the bot and subscribe to callback queries ([d220683](https://github.com/disafronov/django-telegram-q2/commit/d2206838a4d7714d33c68c7906315edb58759883))
* **telegram:** retry transient delivery failures ([51fde3b](https://github.com/disafronov/django-telegram-q2/commit/51fde3bc0b78f4bb018c704fecedeaee7d6d4e37))
* **telegram:** run ACK cleanup as a separate stage before delivery ([3009402](https://github.com/disafronov/django-telegram-q2/commit/30094027e0d7e7e6ce7e44cb5042ea8137db4de4))
* **telegram:** run the ACK attempt before processing ([096852d](https://github.com/disafronov/django-telegram-q2/commit/096852de75c29bcdc3d663ea8fa01c25c72cbf4e))
* **telegram:** store native aiogram updates as input ([1dbc473](https://github.com/disafronov/django-telegram-q2/commit/1dbc47308f9364dd6587a02d24a526594fcd2ade))
* **telegram:** support native aiogram methods as output ([7db3c1d](https://github.com/disafronov/django-telegram-q2/commit/7db3c1dcf695834734451fd315fb8617c91cd9b7))

### Bug Fixes

* **admin:** restore text search for JSON job input ([65f16c7](https://github.com/disafronov/django-telegram-q2/commit/65f16c7da55d14190e8e656ddbdd8263cb0e6226))
* **telegram:** accept events only under the current bot state ([77426f5](https://github.com/disafronov/django-telegram-q2/commit/77426f575b28a8bad9be597066474291c04687aa))
* **telegram:** allow job deletion in admin ([508a11c](https://github.com/disafronov/django-telegram-q2/commit/508a11c9ca6ddf62b6a51a69d43e6f90b7b4887f))
* **telegram:** deliver processing errors as persisted operations ([092ddf7](https://github.com/disafronov/django-telegram-q2/commit/092ddf78bc455e4eaf3f4d77b43a21fd0cfab145))
* **telegram:** discard identity and webhook state from a replaced token ([10ec543](https://github.com/disafronov/django-telegram-q2/commit/10ec5436f67ab785ae665c5e39c2daed224c1121))
* **telegram:** hold a shared Bot row lock during webhook intake ([0b91d15](https://github.com/disafronov/django-telegram-q2/commit/0b91d1560665f1acb6ffa9c6d4e87bff6b72616d))
* **telegram:** honor admin delete permission ([ff58d8e](https://github.com/disafronov/django-telegram-q2/commit/ff58d8e23670ad33ddace78c1705c9735685a72b))
* **telegram:** isolate delivery retry counters per operation ([11683ac](https://github.com/disafronov/django-telegram-q2/commit/11683ac4e0ab9c3b18de5238029076784a2e0017))
* **telegram:** keep active claims out of admin retries ([0605fec](https://github.com/disafronov/django-telegram-q2/commit/0605fec9a7c1792b608c35d1a1cced1a6f20f288))
* **telegram:** lock only job rows while claiming work ([ea5f8d4](https://github.com/disafronov/django-telegram-q2/commit/ea5f8d48dbfbc48728fe083d58fa0ccef6f6ae59))
* **telegram:** measure intake debounce from the acceptance time ([f511fb7](https://github.com/disafronov/django-telegram-q2/commit/f511fb76ef0d659ea99ea5b3ddbf042ce4b0cdea))
* **telegram:** pin storage alias to each attachment ([516c11f](https://github.com/disafronov/django-telegram-q2/commit/516c11f930943014737d63fc26c5dc9a41fa4685))
* **telegram:** require a confirmed identity before using the token ([c9a5fea](https://github.com/disafronov/django-telegram-q2/commit/c9a5fea2023be76c4103953e52b7f6213d6cf408))
* **telegram:** resume delivery in one bot session ([823e99c](https://github.com/disafronov/django-telegram-q2/commit/823e99c0f0cb182f9313eaebb89bb014b2ba6575))
* **telegram:** stamp ACK completion when the attempt ends ([3f84055](https://github.com/disafronov/django-telegram-q2/commit/3f84055fac8f3c51af5b3c8cfa78247293d3e583))

### Code Refactoring

* **telegram:** enforce a unified delivery output invariant ([8afd3a0](https://github.com/disafronov/django-telegram-q2/commit/8afd3a08fefc5216238a3c39b2be3ed116ed9406))

## [1.1.2](https://github.com/disafronov/django-telegram-q2/compare/v1.1.1...v1.1.2) (2026-12-01)

### Code Refactoring

* **telegram:** delegate Bot API to aiogram ([d764c3c](https://github.com/disafronov/django-telegram-q2/commit/d764c3c5b98b746245207cf9c695a614d33a9690))

## [1.1.1](https://github.com/disafronov/django-telegram-q2/compare/v1.1.0...v1.1.1) (2026-11-10)

### Code Refactoring

* deps ([ae3141e](https://github.com/disafronov/django-telegram-q2/commit/ae3141ee03da8485c569ea1b420cfe4e713a0662))

## [1.1.0](https://github.com/disafronov/django-telegram-q2/compare/v1.0.0...v1.1.0) (2026-11-03)

### Features

* deduplicate telegram updates ([dfd31f0](https://github.com/disafronov/django-telegram-q2/commit/dfd31f075dd15922478edbf05497fa65f53d6472))
* retry stale delivery attempts ([69287fc](https://github.com/disafronov/django-telegram-q2/commit/69287fcfc7b29051c1ff20732d7fb98e5eb4fe5d))

### Bug Fixes

* align semantic-release policy and committer sign-off ([55f7590](https://github.com/disafronov/django-telegram-q2/commit/55f759044c9f28cc86991b16b1d19598f58d0835))
* **common:** reject non-AES-SIV key lengths ([172f518](https://github.com/disafronov/django-telegram-q2/commit/172f51853b15af0409abcf5a2cfa67bb5741d492))
* finalize failed delivery attempts ([3b12d8a](https://github.com/disafronov/django-telegram-q2/commit/3b12d8a89c1bf773dbba360163c777f06acaf2df))
* prevent duplicate job processing ([40f3d17](https://github.com/disafronov/django-telegram-q2/commit/40f3d174d78c364b7f60b7f27701cac257f590ee))
* **release:** sign generated releases as GitHub Actions ([427e002](https://github.com/disafronov/django-telegram-q2/commit/427e00252ce62d16bb1c9cab31eb832585abccca))

### Code Refactoring

* deps ([6cc5ed4](https://github.com/disafronov/django-telegram-q2/commit/6cc5ed40c06dd921e318b938a119af5860e290c3))
* unify telegram intake paths ([e668c0d](https://github.com/disafronov/django-telegram-q2/commit/e668c0d1fcd8ad3e7841ade15029e553e15fbb7c))

## [1.1.0-rc.6](https://github.com/disafronov/django-telegram-q2/compare/v1.1.0-rc.5...v1.1.0-rc.6) (2026-10-26)

### Bug Fixes

* align semantic-release policy and committer sign-off ([55f7590](https://github.com/disafronov/django-telegram-q2/commit/55f759044c9f28cc86991b16b1d19598f58d0835))

## [1.1.0-rc.5](https://github.com/disafronov/django-telegram-q2/compare/v1.1.0-rc.4...v1.1.0-rc.5) (2026-10-25)

### Bug Fixes

* **release:** sign generated releases as GitHub Actions ([427e002](https://github.com/disafronov/django-telegram-q2/commit/427e00252ce62d16bb1c9cab31eb832585abccca))

## [1.1.0-rc.4](https://github.com/disafronov/django-telegram-q2/compare/v1.1.0-rc.3...v1.1.0-rc.4) (2026-10-23)

## [1.1.0-rc.3](https://github.com/disafronov/django-telegram-q2/compare/v1.1.0-rc.2...v1.1.0-rc.3) (2026-07-16)

## [1.1.0-rc.2](https://github.com/disafronov/django-telegram-q2/compare/v1.1.0-rc.1...v1.1.0-rc.2) (2026-07-13)

## [1.1.0-rc.1](https://github.com/disafronov/django-telegram-q2/compare/v1.0.0...v1.1.0-rc.1) (2026-07-13)

## 1.0.0 (2026-07-12)
