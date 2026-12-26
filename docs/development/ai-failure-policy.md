# What aimm does when no AI service answers

aimm asks an AI service to rate each listing it finds. A service may be down, out of credit,
rate limited or simply broken. aimm then has a listing it could not rate, and has to decide
what to do with it.

The `ai_failure_policy` option of an item (or of its marketplace) says what to do:

| Policy | What happens to a listing no AI service could rate |
| --- | --- |
| `notify_all` | The listing is notified, as if it had been rated 5. This is aimm's long-standing behaviour, and the default. |
| `notify_none` | Nothing is notified. The listing is recorded with the state `pending`, so a later run can rate it. |
| `queue` | The listing is held and rated again later (after `ai_failure_retry_delay` seconds), until an AI service answers. |

```toml
[item.bike]
search_phrases = "road bike"
ai_failure_policy = "notify_none"
```

An item's policy falls back to its marketplace's, and a marketplace that sets none gets
`notify_all`.

## Which policy to choose

`notify_all` suits a watcher whose notifications are cheap and whose user would rather see a
listing than miss one: an unrated listing is sent with the note that no AI evaluated it.

`notify_none` suits a watcher that must not flood its user: during an AI outage, every
listing that passes the filters would otherwise be notified as if it were a great deal. With
this policy nothing is sent, and the listings are recorded as pending.

`queue` suits a watcher whose notifications must not be lost either: the listings wait until
an AI service answers. A listing that no service ever rates stays in the queue; it is held
until the item is searched again.

## The failures that count as a failure

An AI service that answers is used. A service that raises (a network error, an HTTP error, an
answer aimm cannot parse) is logged and the next service of the item is tried. Only when
**every** service of the item has failed does the policy apply.

aimm retries a failed request itself (`max_retries` in the `[ai.*]` section, ten by default,
waiting five seconds between the tries), so a short outage is usually over before the policy
is used.

## How to tell what happened

The log says what aimm did:

```
[AI] demo failed to evaluate Trek road bike: the model is down
[AI] No AI answered for Trek road bike: it is not notified.
[AI] No AI answered for Trek road bike: it is rated again in 900 seconds.
```

The counter `Failed AI Queries` (`CounterItem.FAILED_AI_QUERY`) counts the requests that
failed, per item.
